"""Single-owner modem engine for the lean REST gateway."""
from __future__ import annotations

from datetime import datetime, timezone
import logging
from collections import deque
import re
import time
import secrets
import threading
from typing import Any

import gammu

from lean_assembler import assemble
from lean_store import MessageStore
from support import acknowledgeRawSms, retrieveRawSms


def _resolve_network_name(network: Any) -> Any:
    """Use Gammu's MCC/MNC database when the modem omits its network name."""
    if not isinstance(network, dict) or str(network.get("NetworkName") or "").strip():
        return network

    code = str(network.get("NetworkCode") or "").strip()
    digits = "".join(character for character in code if character.isdigit())
    if len(digits) in (5, 6) and all(
        character.isdigit() or character.isspace() for character in code
    ):
        code = f"{digits[:3]} {digits[3:]}"
    name = getattr(gammu, "GSMNetworks", {}).get(code)
    return {**network, "NetworkName": name} if name else network


class ModemEngine:
    def __init__(
        self,
        machine: Any,
        store: MessageStore,
        poll_interval: int = 10,
        retention_days: int = 30,
    ) -> None:
        self.machine = machine
        self.store = store
        self.poll_interval = max(5, int(poll_interval))
        self.retention_days = max(1, int(retention_days))
        self._lock = threading.RLock()
        self._session = None
        self._expires = 0.0
        self._calls_until = 0.0
        self._calls = deque(maxlen=64)
        self._ring = None
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.last_poll: str | None = None
        self.last_error: str | None = None
        self.pending_parts = 0
        self.ambiguous_parts = 0

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._thread = threading.Thread(
            target=self._poll_loop, name="modem-poll", daemon=True
        )
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=5)
        with self._lock:
            try:
                self.machine.Terminate()
            except Exception:
                pass

    def _poll_loop(self) -> None:
        due = 0.0
        while not self._stop.is_set():
            try:
                if time.monotonic() >= due:
                    due = time.monotonic() + self.poll_interval
                    self.poll_once()
                if self._calls_until:
                    with self._lock:
                        if time.monotonic() >= self._calls_until:
                            self.calls(False, None)
                        else:
                            self.machine.ReadDevice(False)
                            self._check_ring()
            except Exception as error:
                self.last_error = str(error)
                logging.exception("Modem poll failed")
            self._stop.wait(0.35 if self._calls_until else 1)

    def calls(self, enabled, after):
        """Short lease. Only the modem owner reads unsolicited indications."""
        with self._lock:
            if enabled and not self._calls_until:
                self.machine.SetIncomingCallback(self._call_event)
                try:
                    self.machine.SetIncomingCall(True)
                except Exception:
                    self.machine.SetIncomingCallback(None)
                    raise
            if not enabled and self._calls_until:
                self._calls_until = 0
                self._ring = None
                self._calls.clear()
                self.machine.SetIncomingCallback(None)
                self.machine.SetIncomingCall(False)
            if enabled:
                self._calls_until = time.monotonic() + 75
            rows = list(self._calls)
            for i, row in enumerate(rows):
                if row["id"] == after:
                    return rows[i+1:]
            return rows

    def _call_event(self, machine, event, data):
        if event != "Call" or not self._calls_until:
            return
        status = data["Status"]
        now = time.monotonic()
        number = data.get("Number") or ""
        if not re.fullmatch(r"\+?\d{1,20}", number):
            number = ""
        if status == "IncomingCall":
            if self._ring and ((number and self._ring["number"] and number != self._ring["number"])
                               or now - self._ring["last"] > 15):
                self._emit_call("missed")
            if not self._ring:
                self._ring = dict(call=secrets.token_hex(12), number=number, first=now, sent=False)
            self._ring["last"] = now
            if number:
                self._ring["number"] = number
            self._check_ring()
        elif self._ring and status in ("CallRemoteEnd", "CallLocalEnd", "CallEnd", "CallEstablished"):
            self._emit_call("incoming" if status == "CallEstablished" else "missed")

    def _check_ring(self):
        ring = self._ring
        if not ring:
            return
        now = time.monotonic()
        if now - ring["last"] >= 75:
            self._emit_call("missed")
        elif not ring["sent"] and (ring["number"] or now-ring["first"] >= 2):
            self._emit_call("ringing")

    def _emit_call(self, reason):
        ring = self._ring
        self._calls.append(dict(id=secrets.token_hex(12), call=ring["call"],
                                number=ring["number"], reason=reason))
        if reason == "ringing":
            ring["sent"] = True
        else:
            self._ring = None

    def poll_once(self) -> dict[str, int]:
        """Persist complete messages before deleting exact modem records."""
        with self._lock:
            deleted = self._drain_physical_cleanup()
            records = retrieveRawSms(self.machine)
            result = assemble(records)
            self.pending_parts = len(result.pending)
            self.ambiguous_parts = len(result.ambiguous)
            if result.pending:
                logging.info(
                    "Waiting for multipart SMS: %d physical part(s)",
                    len(result.pending),
                )
            if result.ambiguous:
                logging.error(
                    "Quarantined %d ambiguous SMS part(s)", len(result.ambiguous)
                )

            stored = 0
            for message in result.complete:
                if self.store.enqueue(message):
                    stored += 1
                    logging.info(
                        "Queued SMS id=%s sender=%s parts=%d",
                        message.id[:12], message.number, len(message.parts),
                    )
            deleted += self._drain_physical_cleanup()

            self.store.cleanup(self.retention_days)
            self.last_poll = datetime.now(timezone.utc).isoformat()
            self.last_error = None
            logging.info(
                "Poll complete: physical=%d queued=%d deleted=%d pending=%d",
                len(records), stored, deleted, len(result.pending),
            )
            return {
                "physical": len(records),
                "queued": stored,
                "deleted": deleted,
                "pending": len(result.pending),
                "ambiguous": len(result.ambiguous),
            }

    def _drain_physical_cleanup(self) -> int:
        deleted_count = 0
        for message_id, requested in self.store.cleanup_groups().items():
            acknowledgement = acknowledgeRawSms(self.machine, requested)
            deleted = [int(item) for item in acknowledgement["Deleted"]]
            mismatched = [
                int(item["Location"])
                for item in acknowledgement["Mismatched"]
                if item.get("Location") is not None
            ]
            # A mismatch means this exact physical identity no longer exists.
            # It must be resolved, never retried against a reused SIM slot.
            self.store.resolve_cleanup(message_id, deleted + mismatched)
            deleted_count += len(deleted)
            if acknowledgement["Mismatched"]:
                logging.warning(
                    "Physical SMS cleanup mismatch id=%s details=%s",
                    message_id[:12], acknowledgement["Mismatched"],
                )
        return deleted_count

    def ussd(self, code, session=None):
        with self._lock:
            if self._session and time.monotonic() >= self._expires:
                self._session = None
                self.machine.SetIncomingUSSD(False)
            if session != self._session:
                raise ValueError("USSD session expired or busy")
            replies = []

            def incoming(machine, event, data):
                if event == "Call":
                    self._call_event(machine, event, data)
                if event == "USSD":
                    replies.append(data)

            self._session = None
            self.machine.SetIncomingCallback(incoming)
            try:
                if not session:
                    self.machine.SetIncomingUSSD(True)
                self.machine.DialService(code)
                deadline = time.monotonic() + 30
                while not replies:
                    if time.monotonic() >= deadline or self._stop.wait(0.1):
                        raise TimeoutError("USSD timeout")
                    self.machine.ReadDevice(False)
                reply = replies[0]
                if reply["Status"] == "ActionNeeded":
                    self._session = secrets.token_hex(16)
                    self._expires = time.monotonic() + 60
                return {"text": reply["Text"], "status": reply["Status"], "session": self._session}
            finally:
                self.machine.SetIncomingCallback(self._call_event if self._calls_until else None)
                # Gammu sends AT+CUSD=2 on disable, which terminates a live menu.
                if not self._session:
                    self.machine.SetIncomingUSSD(False)

    def send_sms(
        self,
        number: str,
        text: str,
        *,
        unicode: bool | None = None,
        flash: bool = False,
        smsc: str | None = None,
    ) -> list[Any]:
        if unicode is None:
            unicode = any(ord(character) > 127 for character in text)
        sms_info = {
            "Class": 0 if flash else -1,
            "Unicode": bool(unicode),
            "Entries": [{"ID": "ConcatenatedTextLong", "Buffer": text}],
        }
        encoded = gammu.EncodeSMS(sms_info)
        with self._lock:
            results = []
            for message in encoded:
                message["SMSC"] = {"Number": smsc} if smsc else {"Location": 1}
                message["Number"] = number
                results.append(self.machine.SendSMS(message))
            return results

    def status(self) -> dict[str, Any]:
        with self._lock:
            signal = self.machine.GetSignalQuality()
            network = _resolve_network_name(self.machine.GetNetworkInfo())
            capacity = self.machine.GetSMSStatus()
        return {
            "online": True,
            "last_poll": self.last_poll,
            "last_error": self.last_error,
            "pending_parts": self.pending_parts,
            "ambiguous_parts": self.ambiguous_parts,
            "signal": signal,
            "network": network,
            "capacity": capacity,
            "queue": self.store.counts(),
        }

    def modem_info(self) -> dict[str, Any]:
        with self._lock:
            return {
                "imei": self.machine.GetIMEI(),
                "manufacturer": self.machine.GetManufacturer(),
                "model": self.machine.GetModel(),
                "imsi": self.machine.GetSIMIMSI(),
            }
