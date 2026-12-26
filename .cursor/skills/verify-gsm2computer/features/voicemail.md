# Voicemail upload

## Sub-features

- `POST /voicemail` on the public socket requires the device token and stores the clip under `GSM2COMPUTER_VOICEMAIL_DIR`.
- Re-uploading the same `call_id` returns `duplicate: true` and does not attach twice.
- Temporary `grokcdp attach` failures stay retryable; startup recovers those without redelivering a clip already marked delivered.
- Other public bodies stay capped at 64 KiB. A voicemail body may be up to 25 MiB.
- Isolated verify hubs set `GSM2COMPUTER_VOICEMAIL_DELIVER=0` so a missing `grokcdp` binary does not fail the store path.

## Driving it

```bash
python3 -m unittest hub.tests.test_voicemail -v
```

A live GSM record-then-upload still needs the physical Moto with voicemail mode enabled.
