# ADR 0009: Moto record-then-upload voicemail

- **Status:** accepted
- **Date:** 2026-12-25

## Context

On the Moto g84, live return audio often never reaches the GSM caller, and cellular data drops mid-call. Live WebSocket streaming (ADR 0005, ADR 0008) stays the default for devices that can carry it. The Moto needs a path that does not depend on a live hub socket, Tailscale, or phonetunnel.

## Decision

1. **Opt-in on the phone.** `voicemail_mode` in app prefs. Off keeps the existing live bridge. On, the phone answers the GSM call, records the caller locally under `call-taps/voicemail`, and does not open the live hub WebSocket.
2. **Compress, then upload.** The WAV is encoded to Opus in Ogg when `MediaCodec` Opus is available (Android 10+), else AAC/M4A, else the WAV. The phone POSTs multipart to `POST /voicemail` on `https://gsm.ta3leam.com`, then any other configured hub endpoint. Uploads retry with exponential backoff when the network returns. Device-token auth is the same `X-Gsm-Device-Token` check as the other public phone routes.
3. **Hub store and delivery.** The hub writes the clip under `GSM2COMPUTER_VOICEMAIL_DIR` (default `~/gsm2computer-voicemail`). Re-uploading the same call id is idempotent and does not attach twice. A background worker runs `grokcdp attach <bot> <file> --text <caption> --json` (default bot `cup`). Attach failures stay retryable with capped exponential backoff for the retention window: live voice busy, lock busy, CDP unavailable, timeout, a missing `grokcdp` binary, and an outdated CLI without `attach`. Permanent failure is limited to a missing, empty, or unreadable stored file. On startup the hub recovers pending, retry, and temporary failed recordings, and does not redeliver ones already delivered. The call-review webhook stays monitoring-only.
4. **Retention.** Phone and hub both keep a 30-day rolling window (`GSM2COMPUTER_VOICEMAIL_RETENTION_DAYS`). Pending phone uploads stay until delivered or that window expires. If the bridge process dies mid-call, startup turns leftover `recording` sidecars into pending uploads and skips a clip the current process is still writing. Call ids are `vm-<UTC timestamp to the millisecond>-<nonce>` so two calls in the same second stay distinct.
5. **Public body cap.** Other public HTTP bodies stay at 64 KiB. `/voicemail` accepts up to 25 MiB plus multipart overhead, matching `grokcdp attach`.

## Consequences

- Live WebSocket calls, `/calls`, SMS, and portal routes are unchanged when voicemail mode is off.
- Deploy hub and APK together before enabling the phone checkbox.
- `grokcdp attach` must be installed on the hub host (`GSM2COMPUTER_GROKCDP_BIN`). Delivery waits and retries if CDP is busy; it does not fall back to the webhook.
