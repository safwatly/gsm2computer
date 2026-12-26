# Record-then-upload voicemail

The Moto can record a GSM call locally and upload the clip after hangup.
Live WebSocket audio is unchanged unless the phone enables voicemail mode.

## Phone

Settings → Hub configuration → **Record calls and upload as voicemail**.

The bridge answers the call, writes `call-taps/voicemail/<call-id>/caller.wav`,
compresses to Opus/Ogg when the encoder exists, and POSTs to
`https://gsm.ta3leam.com/voicemail` with `X-Gsm-Device-Token`. Failed uploads
stay on disk and retry with exponential backoff. Recordings older than 30 days
are deleted.

## Hub

`POST /voicemail` is a public phone route (device token required on the public
entrance). Body may be multipart (`file` plus `call_id`, `timestamp`,
`duration_sec`, `device_id`, optional `sha256` and `number`) or a raw audio
body with `X-Gsm-Call-Id` and related headers.

The hub stores the file, skips a second delivery when the same call id is
uploaded again, and runs:

```bash
grokcdp attach cup /path/to/recording.opus --text 'Phone voicemail recording …' --json
```

The caption tells the bot this is a recorded call and to reply by SMS.
Attach failures retry with capped exponential backoff until the recording
ages out of retention. That includes live voice busy, lock busy, CDP down,
a missing `grokcdp` binary, and an outdated CLI without `attach`. A missing
or unreadable stored file is permanent. Hub startup requeues pending, retry,
and temporary failed deliveries, and leaves delivered clips alone.

| var | default |
| --- | --- |
| GSM2COMPUTER_VOICEMAIL_DIR | ~/gsm2computer-voicemail |
| GSM2COMPUTER_VOICEMAIL_RETENTION_DAYS | 30 |
| GSM2COMPUTER_VOICEMAIL_BOT | cup |
| GSM2COMPUTER_GROKCDP_BIN | ~/bin/grokcdp |
| GSM2COMPUTER_VOICEMAIL_DELIVER | 1 (set 0 to store only) |
| GSM2COMPUTER_VOICEMAIL_ATTACH_TIMEOUT_S | 60 |

`GET /health` includes a `voicemail` snapshot (counts and last call id).
The existing call-end webhook is not used to deliver the audio.
