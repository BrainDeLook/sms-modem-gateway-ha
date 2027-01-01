# SMS Modem Gateway for Home Assistant

Reliable minimal add-on for USB GSM modems. It uses `python-gammu` only as the
modem driver and implements multipart UDH assembly, durable delivery and the
REST contract in its own code.

## Installation

Add this repository to **Settings → Add-ons → Add-on Store → Repositories**:

```text
https://github.com/BrainDeLook/sms-modem-gateway-ha
```

Install **SMS Modem Gateway**. Do not run another gateway
against the same serial device at the same time.

Then install [SMS Gammu Viewer](https://github.com/BrainDeLook/sms-gammu-viewer-ha)
through HACS and configure it to use the add-on REST API on port `5000`.

## Gateway 0.2.0

Optional incoming call detection uses authenticated `POST /v1/calls`. Send `enabled` (boolean) and the last event id in `after`. The gateway keeps 64 events in memory. Refresh the lease within 75 seconds or disable it explicitly. The existing modem thread handles Gammu events, including during USSD. Requires unsolicited call indications from the modem. Missing end indications are inferred after 75 seconds without a ring. No audio or automatic answer.


Supervisor advertises the gateway host and internal port to SMS Gammu Viewer.
Credentials are entered separately in the integration. A manually configured
gateway continues to work.

The following operations require the same HTTP Basic credentials as the inbox.

- `POST /v1/ussd` accepts JSON with a `code` such as `*102#`. Check the code and
  fees with your carrier first. A menu response includes a `session` token.
  Send it with the numeric reply within 60 seconds. Modem and network support
  vary. A timeout does not guarantee that the operator ignored the request.
- `POST /v1/sms` accepts an optional `operation` of 32 lowercase hexadecimal
  characters. Reuse it only for the identical request. A confirmed duplicate
  returns the cached success. A changed payload or uncertain outcome returns
  HTTP 409.
- `GET /v1/sms/{operation}` reports `missing`, `unknown` or `sent`. The latter
  means the modem accepted the submission. It does not confirm delivery to the
  recipient. Never automatically repeat an uncertain submission.

## Reliability model

1. Read physical records without `gammu.LinkSMS`.
2. Parse standard 8-bit and 16-bit concatenation UDH.
3. Wait for an exact, conflict-free set of parts.
4. Commit the logical SMS and its physical cleanup journal to SQLite.
5. Delete only modem records whose location fingerprint still matches.
6. Deliver the logical message through a durable ID-based REST queue.

MQTT is intentionally not included. Voice calls are handled directly by the
integration through a separate modem serial port.
