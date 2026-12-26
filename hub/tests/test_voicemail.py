"""Voicemail upload, idempotency, retention, and grokcdp attach delivery."""
from __future__ import annotations

import asyncio
import hashlib
import importlib.util
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path

_TMP = Path(tempfile.mkdtemp(prefix="gsm-voicemail-"))
os.environ["GSM2COMPUTER_PORTAL_DB"] = str(_TMP / "portal.sqlite")
os.environ["GSM2COMPUTER_DEVICE_TOKENS"] = str(_TMP / "device-tokens.json")
os.environ["GSM2COMPUTER_LINK_GAP_LOG"] = str(_TMP / "gaps.jsonl")
os.environ["GSM2COMPUTER_OPENCLAW_TALK"] = "off"
os.environ["GSM2COMPUTER_PUBLIC_ENABLE"] = "0"
os.environ.setdefault("GSM2COMPUTER_HUB_HOST", "127.0.0.1")
os.environ["GSM2COMPUTER_VOICEMAIL_DIR"] = str(_TMP / "voicemail")
os.environ["GSM2COMPUTER_VOICEMAIL_RETENTION_DAYS"] = "30"
os.environ["GSM2COMPUTER_VOICEMAIL_BOT"] = "cup"
os.environ["GSM2COMPUTER_VOICEMAIL_DELIVER"] = "1"

HUB_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(HUB_DIR))

from device_auth import Entrance, generate_token, public_route_allowed, write_device_token  # noqa: E402
from voicemail import (  # noqa: E402
    VoicemailService,
    VoicemailStore,
    attach_argv,
    backoff_for_attempt,
    caption_for,
    deliver_one,
    handle_upload,
    parse_multipart,
    retry_delay_remaining,
)

_HUB_SPEC = importlib.util.spec_from_file_location("gsm2computer_hub_voicemail", HUB_DIR / "hub.py")
assert _HUB_SPEC and _HUB_SPEC.loader
hub = importlib.util.module_from_spec(_HUB_SPEC)
_HUB_SPEC.loader.exec_module(hub)

TOKEN = generate_token()
DEVICE = "moto-g84"
AUDIO = b"OggS" + b"\x00" * 64
SHA = hashlib.sha256(AUDIO).hexdigest()


def _write_tokens() -> None:
    path = Path(os.environ["GSM2COMPUTER_DEVICE_TOKENS"])
    if path.exists():
        path.unlink()
    write_device_token(path, DEVICE, TOKEN)
    hub.TOKENS.reload_if_needed()


def _multipart(fields: dict[str, str], filename: str, audio: bytes, ctype: str = "audio/ogg") -> tuple[bytes, str]:
    boundary = "----gsmvoicemail"
    chunks: list[bytes] = []
    for name, value in fields.items():
        chunks.append(
            (
                f"--{boundary}\r\n"
                f'Content-Disposition: form-data; name="{name}"\r\n\r\n'
                f"{value}\r\n"
            ).encode("utf-8")
        )
    chunks.append(
        (
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="file"; filename="{filename}"\r\n'
            f"Content-Type: {ctype}\r\n\r\n"
        ).encode("utf-8")
        + audio
        + b"\r\n"
    )
    chunks.append(f"--{boundary}--\r\n".encode("ascii"))
    return b"".join(chunks), f"multipart/form-data; boundary={boundary}"


async def _http(
    port: int,
    method: str,
    path: str,
    headers: dict[str, str] | None = None,
    body: bytes = b"",
) -> tuple[int, dict, bytes]:
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    header_lines = [
        f"{method} {path} HTTP/1.1",
        "Host: 127.0.0.1",
        f"Content-Length: {len(body)}",
        "Connection: close",
    ]
    for key, value in (headers or {}).items():
        header_lines.append(f"{key}: {value}")
    writer.write(("\r\n".join(header_lines) + "\r\n\r\n").encode("ascii") + body)
    await writer.drain()
    raw = await reader.read()
    writer.close()
    await writer.wait_closed()
    head, _, payload = raw.partition(b"\r\n\r\n")
    lines = head.decode("iso-8859-1").split("\r\n")
    status = int(lines[0].split()[1])
    parsed: dict[str, str] = {}
    for line in lines[1:]:
        if ":" in line:
            name, value = line.split(":", 1)
            parsed[name.strip().lower()] = value.strip()
    return status, parsed, payload


class MultipartTests(unittest.TestCase):
    def test_parse_multipart_reads_fields_and_file(self) -> None:
        body, ctype = _multipart(
            {"call_id": "call-1", "duration_sec": "12"},
            "clip.opus",
            AUDIO,
        )
        fields, audio, filename, file_ctype = parse_multipart(ctype, body)
        self.assertEqual(fields["call_id"], "call-1")
        self.assertEqual(audio, AUDIO)
        self.assertEqual(filename, "clip.opus")
        self.assertIn("ogg", file_ctype)


class StoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp(prefix="gsm-vm-store-"))
        self.store = VoicemailStore(self.root)

    def test_store_and_idempotent_reupload(self) -> None:
        first = self.store.store_upload(
            call_id="call-abc",
            audio=AUDIO,
            filename="clip.opus",
            content_type="audio/ogg",
            timestamp="2026-12-25T01:00:00Z",
            duration_sec=9,
            device_id=DEVICE,
            sha256=SHA,
            number="+15551212",
        )
        self.assertEqual(first.status, 201)
        self.assertFalse(first.body["duplicate"])
        second = self.store.store_upload(
            call_id="call-abc",
            audio=AUDIO + b"xx",
            filename="clip.opus",
            content_type="audio/ogg",
            timestamp="2026-12-25T01:00:00Z",
            duration_sec=9,
            device_id=DEVICE,
        )
        self.assertEqual(second.status, 200)
        self.assertTrue(second.body["duplicate"])
        stored = list((self.root / "call-abc").glob("recording.*"))
        self.assertEqual(len(stored), 1)
        self.assertEqual(stored[0].read_bytes(), AUDIO)

    def test_sha256_mismatch_is_rejected(self) -> None:
        with self.assertRaises(ValueError):
            self.store.store_upload(
                call_id="call-bad-hash",
                audio=AUDIO,
                filename="clip.wav",
                content_type="audio/wav",
                timestamp="",
                duration_sec=1,
                device_id=DEVICE,
                sha256="0" * 64,
            )

    def test_rejects_path_traversal_call_id(self) -> None:
        with self.assertRaises(ValueError):
            self.store.store_upload(
                call_id="../etc/passwd",
                audio=AUDIO,
                filename="clip.ogg",
                content_type="audio/ogg",
                timestamp="",
                duration_sec=1,
                device_id=DEVICE,
            )

    def test_retention_deletes_only_expired(self) -> None:
        self.store.store_upload(
            call_id="old-call",
            audio=AUDIO,
            filename="clip.ogg",
            content_type="audio/ogg",
            timestamp="",
            duration_sec=1,
            device_id=DEVICE,
        )
        self.store.store_upload(
            call_id="new-call",
            audio=AUDIO,
            filename="clip.ogg",
            content_type="audio/ogg",
            timestamp="",
            duration_sec=1,
            device_id=DEVICE,
        )
        old = self.store.get("old-call")
        assert old is not None
        old["stored_at"] = "2020-01-01T00:00:00Z"
        self.store.mark("old-call", stored_at=old["stored_at"])
        removed = self.store.cleanup(now=time.time())
        self.assertIn("old-call", removed)
        self.assertIsNone(self.store.get("old-call"))
        self.assertIsNotNone(self.store.get("new-call"))
        self.assertFalse((self.root / "old-call").exists())
        self.assertTrue((self.root / "new-call").is_dir())

    def test_caption_asks_for_sms_reply(self) -> None:
        text = caption_for(
            {
                "timestamp": "2026-12-25T01:02:03Z",
                "duration_sec": 14,
                "number": "+15550001",
            }
        )
        self.assertIn("Phone voicemail recording", text)
        self.assertIn("2026-12-25T01:02:03Z", text)
        self.assertIn("14s", text)
        self.assertIn("reply by SMS", text)

    def test_handle_upload_from_headers(self) -> None:
        result = handle_upload(
            self.store,
            {
                "content-type": "audio/ogg",
                "x-gsm-call-id": "hdr-1",
                "x-gsm-duration": "3",
                "x-gsm-sha256": SHA,
            },
            AUDIO,
            device_id=DEVICE,
        )
        self.assertEqual(result.status, 201)
        self.assertEqual(result.body["call_id"], "hdr-1")


class DeliveryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp(prefix="gsm-vm-del-"))
        self.store = VoicemailStore(self.root)
        self.store.store_upload(
            call_id="del-1",
            audio=AUDIO,
            filename="clip.opus",
            content_type="audio/ogg",
            timestamp="2026-12-25T03:00:00Z",
            duration_sec=8,
            device_id=DEVICE,
            number="+15550002",
        )
        self.calls: list[list[str]] = []

    async def test_attach_success_marks_delivered(self) -> None:
        async def runner(args, timeout_s):
            self.calls.append(list(args))
            return {"rc": 0, "json": {"ok": True, "sent": True}, "ms": 12, "error": None}

        result = await deliver_one(self.store, "del-1", runner=runner)
        self.assertTrue(result["ok"])
        self.assertEqual(self.store.get("del-1")["delivery"], "delivered")
        self.assertEqual(self.calls[0][:3], ["attach", "cup", str(self.root / "del-1" / "recording.opus")])
        self.assertIn("--text", self.calls[0])
        self.assertIn("--json", self.calls[0])
        self.assertIn("reply by SMS", self.calls[0][self.calls[0].index("--text") + 1])

        again = await deliver_one(self.store, "del-1", runner=runner)
        self.assertTrue(again.get("duplicate"))
        self.assertEqual(len(self.calls), 1)

    async def test_lock_busy_is_retryable(self) -> None:
        async def runner(args, timeout_s):
            return {"rc": 4, "json": {"ok": False, "error": "lock busy"}, "ms": 3, "error": "lock busy"}

        result = await deliver_one(self.store, "del-1", runner=runner)
        self.assertFalse(result["ok"])
        self.assertTrue(result["retry"])
        self.assertEqual(self.store.get("del-1")["delivery"], "retry")

    async def test_outdated_grokcdp_exit_2_is_retryable(self) -> None:
        async def runner(args, timeout_s):
            return {"rc": 2, "json": {"ok": False}, "ms": 1, "error": "unknown command attach"}

        result = await deliver_one(self.store, "del-1", runner=runner)
        self.assertTrue(result["retry"])
        self.assertEqual(self.store.get("del-1")["delivery"], "retry")
        self.assertEqual(self.store.get("del-1")["failure_kind"], "temporary")

    async def test_missing_grokcdp_exit_127_is_retryable(self) -> None:
        async def runner(args, timeout_s):
            return {"rc": 127, "json": None, "ms": 0, "error": "No such file or directory"}

        result = await deliver_one(self.store, "del-1", runner=runner)
        self.assertTrue(result["retry"])
        self.assertEqual(self.store.get("del-1")["delivery"], "retry")

    async def test_live_voice_busy_exit_5_is_retryable(self) -> None:
        async def runner(args, timeout_s):
            return {"rc": 5, "json": {"ok": False, "error": "live voice on"}, "ms": 2, "error": "live voice on"}

        result = await deliver_one(self.store, "del-1", runner=runner)
        self.assertTrue(result["retry"])
        self.assertEqual(self.store.get("del-1")["delivery"], "retry")

    async def test_temporary_failure_stays_retryable_after_many_attempts(self) -> None:
        self.store.mark("del-1", attempts=12, delivery="retry")

        async def runner(args, timeout_s):
            return {"rc": 5, "json": {"ok": False}, "ms": 1, "error": "live voice on"}

        result = await deliver_one(self.store, "del-1", runner=runner)
        self.assertTrue(result["retry"])
        item = self.store.get("del-1")
        self.assertEqual(item["delivery"], "retry")
        self.assertEqual(item["attempts"], 13)
        self.assertEqual(backoff_for_attempt(13), 60.0)
        self.assertEqual(backoff_for_attempt(40), 60.0)

    async def test_missing_stored_file_is_permanent(self) -> None:
        item = self.store.get("del-1")
        Path(item["path"]).unlink()

        async def runner(args, timeout_s):
            raise AssertionError("attach must not run when the stored file is gone")

        result = await deliver_one(self.store, "del-1", runner=runner)
        self.assertFalse(result["retry"])
        stored = self.store.get("del-1")
        self.assertEqual(stored["delivery"], "failed")
        self.assertEqual(stored["failure_kind"], "permanent")
        self.assertEqual(stored["last_error"], "recording file missing")

    def test_retry_delay_uses_elapsed_backoff(self) -> None:
        remaining = retry_delay_remaining(
            {
                "delivery": "retry",
                "attempts": 1,
                "last_attempt_at": "2020-01-01T00:00:00Z",
            },
            now=time.time(),
        )
        self.assertEqual(remaining, 0.0)

    def test_attach_argv_matches_cli_contract(self) -> None:
        argv = attach_argv("cup", "/tmp/clip.opus", "hello")
        self.assertEqual(argv, ["attach", "cup", "/tmp/clip.opus", "--text", "hello", "--json"])


class HttpUploadTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        _write_tokens()
        hub._active_entrances.clear()
        self.tailscale = Entrance("tailscale", "127.0.0.1", 0, False)
        self.public = Entrance("public", "127.0.0.1", 0, True)
        self.servers = [
            await hub.listen_entrance(self.tailscale),
            await hub.listen_entrance(self.public),
        ]
        hub._active_entrances.extend([self.tailscale, self.public])
        self.delivered: list[str] = []

        async def runner(args, timeout_s):
            self.delivered.append(args[2])
            return {"rc": 0, "json": {"ok": True, "sent": True}, "ms": 1, "error": None}

        hub.voicemail_service.set_runner(runner)
        await hub.voicemail_service.start()

    async def asyncTearDown(self) -> None:
        await hub.voicemail_service.stop()
        hub.voicemail_service.set_runner(None)
        for server in self.servers:
            server.close()
            await server.wait_closed()
        hub._active_entrances.clear()

    def test_public_allowlist_includes_voicemail(self) -> None:
        self.assertTrue(public_route_allowed("POST", "/voicemail", {}))
        self.assertFalse(public_route_allowed("GET", "/voicemail", {}))

    async def test_public_upload_requires_token_and_stores(self) -> None:
        body, ctype = _multipart(
            {
                "call_id": "http-upload-1",
                "timestamp": "2026-12-25T04:00:00Z",
                "duration_sec": "11",
                "device_id": DEVICE,
                "sha256": SHA,
                "number": "+15550003",
            },
            "clip.opus",
            AUDIO,
        )
        pub = self.public.listen_port
        status, _, payload = await _http(
            pub,
            "POST",
            "/voicemail",
            {"Content-Type": ctype},
            body,
        )
        self.assertEqual(status, 401)

        status, _, payload = await _http(
            pub,
            "POST",
            "/voicemail",
            {"Content-Type": ctype, "X-Gsm-Device-Token": TOKEN},
            body,
        )
        self.assertEqual(status, 201, payload)
        data = json.loads(payload)
        self.assertTrue(data["ok"])
        self.assertFalse(data["duplicate"])

        status, _, payload = await _http(
            pub,
            "POST",
            "/voicemail",
            {"Content-Type": ctype, "X-Gsm-Device-Token": TOKEN},
            body,
        )
        self.assertEqual(status, 200, payload)
        self.assertTrue(json.loads(payload)["duplicate"])

        # Delivery is async; wait briefly for the mocked attach.
        for _ in range(40):
            item = hub.voicemail_service.store.get("http-upload-1")
            if item and item.get("delivery") == "delivered":
                break
            await asyncio.sleep(0.05)
        item = hub.voicemail_service.store.get("http-upload-1")
        self.assertIsNotNone(item)
        self.assertEqual(item["delivery"], "delivered")
        self.assertEqual(len(self.delivered), 1)

        status, _, health = await _http(self.tailscale.listen_port, "GET", "/health")
        self.assertEqual(status, 200)
        self.assertIn("voicemail", json.loads(health))

    async def test_public_sms_body_limit_unchanged(self) -> None:
        huge = b"x" * (70 * 1024)
        status, _, payload = await _http(
            self.public.listen_port,
            "POST",
            "/sms",
            {"X-Gsm-Device-Token": TOKEN, "Content-Type": "application/json"},
            huge,
        )
        self.assertEqual(status, 413)
        self.assertIn("too large", json.loads(payload)["error"])


class ServiceQueueTests(unittest.IsolatedAsyncioTestCase):
    async def test_duplicate_upload_does_not_redeliver(self) -> None:
        root = Path(tempfile.mkdtemp(prefix="gsm-vm-svc-"))
        service = VoicemailService(VoicemailStore(root))
        calls = {"n": 0}

        async def runner(args, timeout_s):
            calls["n"] += 1
            return {"rc": 0, "json": {"ok": True}, "ms": 1, "error": None}

        service.set_runner(runner)
        await service.start()
        try:
            body, ctype = _multipart({"call_id": "svc-1", "duration_sec": "2"}, "a.ogg", AUDIO)
            first = service.handle_http({"content-type": ctype}, body, device_id=DEVICE)
            self.assertEqual(first.status, 201)
            for _ in range(40):
                item = service.store.get("svc-1")
                if item and item.get("delivery") == "delivered":
                    break
                await asyncio.sleep(0.05)
            second = service.handle_http({"content-type": ctype}, body, device_id=DEVICE)
            self.assertEqual(second.status, 200)
            await asyncio.sleep(0.1)
            self.assertEqual(calls["n"], 1)
        finally:
            await service.stop()

    async def test_startup_recovers_failed_temporary_delivery(self) -> None:
        root = Path(tempfile.mkdtemp(prefix="gsm-vm-recover-"))
        store = VoicemailStore(root)
        store.store_upload(
            call_id="recover-temp",
            audio=AUDIO,
            filename="clip.opus",
            content_type="audio/ogg",
            timestamp="2026-12-25T03:00:00Z",
            duration_sec=8,
            device_id=DEVICE,
        )
        store.mark(
            "recover-temp",
            delivery="failed",
            attempts=12,
            last_rc=5,
            last_error="live voice on",
            last_attempt_at="2020-01-01T00:00:00Z",
        )
        store.store_upload(
            call_id="already-delivered",
            audio=AUDIO,
            filename="clip.opus",
            content_type="audio/ogg",
            timestamp="2026-12-25T03:00:00Z",
            duration_sec=4,
            device_id=DEVICE,
        )
        store.mark("already-delivered", delivery="delivered", delivered_at="2026-12-25T03:01:00Z")
        store.store_upload(
            call_id="missing-file",
            audio=AUDIO,
            filename="clip.opus",
            content_type="audio/ogg",
            timestamp="2026-12-25T03:00:00Z",
            duration_sec=4,
            device_id=DEVICE,
        )
        missing = store.get("missing-file")
        Path(missing["path"]).unlink()
        store.mark(
            "missing-file",
            delivery="failed",
            failure_kind="permanent",
            last_error="recording file missing",
        )

        delivered: list[str] = []

        async def runner(args, timeout_s):
            delivered.append(Path(args[2]).parent.name)
            return {"rc": 0, "json": {"ok": True}, "ms": 1, "error": None}

        service = VoicemailService(store)
        service.set_runner(runner)
        await service.start()
        try:
            for _ in range(40):
                item = store.get("recover-temp")
                if item and item.get("delivery") == "delivered":
                    break
                await asyncio.sleep(0.05)
            self.assertEqual(store.get("recover-temp")["delivery"], "delivered")
            self.assertEqual(store.get("already-delivered")["delivery"], "delivered")
            self.assertEqual(store.get("missing-file")["delivery"], "failed")
            self.assertEqual(delivered, ["recover-temp"])
        finally:
            await service.stop()

    async def test_reupload_requeues_failed_temporary_delivery(self) -> None:
        root = Path(tempfile.mkdtemp(prefix="gsm-vm-requeue-"))
        store = VoicemailStore(root)
        service = VoicemailService(store)
        ready = {"ok": False}
        calls = {"n": 0}

        async def runner(args, timeout_s):
            calls["n"] += 1
            if not ready["ok"]:
                return {"rc": 127, "json": None, "ms": 0, "error": "grokcdp missing"}
            return {"rc": 0, "json": {"ok": True}, "ms": 1, "error": None}

        service.set_runner(runner)
        await service.start()
        try:
            body, ctype = _multipart({"call_id": "requeue-1", "duration_sec": "2"}, "a.ogg", AUDIO)
            first = service.handle_http({"content-type": ctype}, body, device_id=DEVICE)
            self.assertEqual(first.status, 201)
            for _ in range(40):
                item = store.get("requeue-1")
                if item and item.get("delivery") == "retry" and calls["n"] >= 1:
                    break
                await asyncio.sleep(0.05)
            store.mark(
                "requeue-1",
                delivery="failed",
                last_rc=127,
                last_error="grokcdp missing",
                last_attempt_at="2020-01-01T00:00:00Z",
            )
            ready["ok"] = True
            second = service.handle_http({"content-type": ctype}, body, device_id=DEVICE)
            self.assertEqual(second.status, 200)
            self.assertTrue(second.body["duplicate"])
            self.assertEqual(second.body["delivery"], "retry")
            for _ in range(40):
                item = store.get("requeue-1")
                if item and item.get("delivery") == "delivered":
                    break
                await asyncio.sleep(0.05)
            self.assertEqual(store.get("requeue-1")["delivery"], "delivered")
            self.assertGreaterEqual(calls["n"], 2)
        finally:
            await service.stop()
