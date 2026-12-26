#!/usr/bin/env python3
"""Record-then-upload voicemail ingest, storage, retention, and Grok Bot delivery.

The phone records the caller locally and POSTs the finished clip to
``POST /voicemail``. This module stores the file, keeps a rolling retention
window, and delivers each new recording into a Grok Bot chat with
``grokcdp attach``. The existing call-review webhook is not the delivery path.

Environment:

* ``GSM2COMPUTER_VOICEMAIL_DIR`` — store root (default ``~/gsm2computer-voicemail``)
* ``GSM2COMPUTER_VOICEMAIL_RETENTION_DAYS`` — rolling window (default 30)
* ``GSM2COMPUTER_VOICEMAIL_BOT`` — target bot (default ``cup``)
* ``GSM2COMPUTER_GROKCDP_BIN`` — attach CLI (default ``~/bin/grokcdp``)
* ``GSM2COMPUTER_VOICEMAIL_DELIVER`` — set ``0`` to store without attaching
* ``GSM2COMPUTER_VOICEMAIL_ATTACH_TIMEOUT_S`` — per-attempt timeout (default 60)
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import shutil
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping, Optional

LOG = logging.getLogger("gsm2computer-hub")

ALLOWED_EXTENSIONS = frozenset({".opus", ".ogg", ".wav", ".mp3", ".m4a"})
CONTENT_TYPE_EXT = {
    "audio/opus": ".opus",
    "audio/ogg": ".ogg",
    "application/ogg": ".ogg",
    "audio/wav": ".wav",
    "audio/x-wav": ".wav",
    "audio/wave": ".wav",
    "audio/mpeg": ".mp3",
    "audio/mp3": ".mp3",
    "audio/mp4": ".m4a",
    "audio/m4a": ".m4a",
    "audio/x-m4a": ".m4a",
}
CALL_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,79}$")
SHA256_RE = re.compile(r"^[0-9a-fA-F]{64}$")
# grokcdp attach refuses files larger than 25 MiB.
MAX_VOICEMAIL_BYTES = 25 * 1024 * 1024
# Multipart overhead on top of the audio file.
MAX_VOICEMAIL_BODY_BYTES = MAX_VOICEMAIL_BYTES + 64 * 1024
VOICEMAIL_BODY_TIMEOUT_S = 120.0
INDEX_NAME = "index.json"
META_NAME = "meta.json"
# Attach CLI failures stay retryable: live voice busy, lock busy, CDP down,
# timeout, a missing binary (127), and an outdated grokcdp without attach (2).
# Permanent delivery failure is reserved for a missing, empty, or unreadable
# stored recording.
RETRYABLE_ATTACH_RC = frozenset({1, 2, 3, 4, 5, 124, 127})
DELIVER_BACKOFF_S = (2.0, 4.0, 8.0, 16.0, 30.0, 60.0)
PERMANENT_FILE_ERRORS = frozenset(
    {
        "recording file missing",
        "recording file empty",
        "recording file unreadable",
    }
)

AttachRunner = Callable[[list[str], float], dict[str, Any]]


def voicemail_dir() -> Path:
    raw = os.environ.get("GSM2COMPUTER_VOICEMAIL_DIR", "").strip()
    if raw:
        return Path(raw)
    return Path.home() / "gsm2computer-voicemail"


def retention_days() -> int:
    raw = os.environ.get("GSM2COMPUTER_VOICEMAIL_RETENTION_DAYS", "30").strip() or "30"
    try:
        days = int(raw)
    except ValueError:
        days = 30
    return max(1, days)


def voicemail_bot() -> str:
    return os.environ.get("GSM2COMPUTER_VOICEMAIL_BOT", "cup").strip() or "cup"


def grokcdp_bin() -> str:
    raw = os.environ.get("GSM2COMPUTER_GROKCDP_BIN", "").strip()
    if raw:
        return raw
    return str(Path.home() / "bin" / "grokcdp")


def deliver_enabled() -> bool:
    return os.environ.get("GSM2COMPUTER_VOICEMAIL_DELIVER", "1").lower() not in (
        "0",
        "false",
        "no",
        "off",
    )


def attach_timeout_s() -> float:
    raw = os.environ.get("GSM2COMPUTER_VOICEMAIL_ATTACH_TIMEOUT_S", "60").strip() or "60"
    try:
        return max(5.0, float(raw))
    except ValueError:
        return 60.0


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def sanitize_call_id(raw: str) -> str:
    cleaned = (raw or "").strip()
    if not CALL_ID_RE.fullmatch(cleaned):
        raise ValueError("call id must be 1–80 characters of letters, digits, '.', '_' or '-'")
    return cleaned


def extension_for(filename: str, content_type: str) -> str:
    name = (filename or "").strip().lower()
    suffix = Path(name).suffix
    if suffix in ALLOWED_EXTENSIONS:
        return suffix
    ctype = (content_type or "").split(";", 1)[0].strip().lower()
    mapped = CONTENT_TYPE_EXT.get(ctype)
    if mapped:
        return mapped
    raise ValueError("recording must be .opus, .ogg, .wav, .mp3, or .m4a")


def caption_for(meta: Mapping[str, Any]) -> str:
    started = str(meta.get("timestamp") or meta.get("started_at") or "").strip() or "unknown time"
    duration = meta.get("duration_sec")
    try:
        duration_s = int(duration)
        duration_text = f"{duration_s}s"
    except (TypeError, ValueError):
        duration_text = "unknown duration"
    number = str(meta.get("number") or "").strip()
    device = str(meta.get("device_id") or "").strip()
    who = number or device or "the gateway phone"
    return (
        f"Phone voicemail recording from {who} at {started}, duration {duration_text}. "
        "This is a recorded GSM call, not a live voice session. Please reply by SMS."
    )


def parse_multipart(content_type: str, body: bytes) -> tuple[dict[str, str], bytes, str, str]:
    """Return (fields, file_bytes, filename, file_content_type)."""
    match = re.search(r'boundary="?([^";]+)"?', content_type or "", re.IGNORECASE)
    if not match:
        raise ValueError("multipart boundary missing")
    boundary = match.group(1).encode("ascii", "strict")
    delimiter = b"--" + boundary
    fields: dict[str, str] = {}
    file_bytes = b""
    filename = ""
    file_ctype = ""
    parts = body.split(delimiter)
    for part in parts:
        if not part or part in (b"--", b"--\r\n", b"\r\n"):
            continue
        if part.startswith(b"--"):
            continue
        if part.startswith(b"\r\n"):
            part = part[2:]
        if part.endswith(b"\r\n"):
            part = part[:-2]
        header_blob, sep, payload = part.partition(b"\r\n\r\n")
        if not sep:
            continue
        headers = header_blob.decode("iso-8859-1", "replace")
        disposition = ""
        part_ctype = ""
        for line in headers.split("\r\n"):
            lower = line.lower()
            if lower.startswith("content-disposition:"):
                disposition = line.split(":", 1)[1].strip()
            elif lower.startswith("content-type:"):
                part_ctype = line.split(":", 1)[1].strip()
        name_match = re.search(r'name="([^"]+)"', disposition)
        if not name_match:
            continue
        name = name_match.group(1)
        file_match = re.search(r'filename="([^"]*)"', disposition)
        if file_match is not None or name in ("file", "recording", "audio"):
            file_bytes = payload
            filename = file_match.group(1) if file_match else name
            file_ctype = part_ctype
        else:
            fields[name] = payload.decode("utf-8", "replace")
    if not file_bytes:
        raise ValueError("recording file missing")
    return fields, file_bytes, filename, file_ctype


@dataclass
class UploadResult:
    status: int
    body: dict[str, Any]


class VoicemailStore:
    """On-disk recordings plus a small index for idempotent delivery."""

    def __init__(self, root: Optional[Path] = None) -> None:
        self.root = Path(root) if root is not None else voicemail_dir()
        self._lock = asyncio.Lock() if _loop_running() else None
        self._thread_lock = __import__("threading").Lock()

    def _index_path(self) -> Path:
        return self.root / INDEX_NAME

    def ensure_root(self) -> None:
        self.root.mkdir(parents=True, exist_ok=True)

    def load_index(self) -> dict[str, Any]:
        path = self._index_path()
        if not path.is_file():
            return {"recordings": {}}
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            LOG.warning("voicemail index unreadable at %s", path)
            return {"recordings": {}}
        if not isinstance(data, dict) or not isinstance(data.get("recordings"), dict):
            return {"recordings": {}}
        return data

    def save_index(self, index: dict[str, Any]) -> None:
        self.ensure_root()
        path = self._index_path()
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(index, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        tmp.replace(path)

    def recording_dir(self, call_id: str) -> Path:
        return self.root / call_id

    def get(self, call_id: str) -> Optional[dict[str, Any]]:
        recs = self.load_index().get("recordings") or {}
        item = recs.get(call_id)
        return dict(item) if isinstance(item, dict) else None

    def list_pending(self) -> list[dict[str, Any]]:
        recs = self.load_index().get("recordings") or {}
        pending = []
        for item in recs.values():
            if isinstance(item, dict) and delivery_needs_retry(item):
                pending.append(dict(item))
        pending.sort(key=lambda row: str(row.get("stored_at") or ""))
        return pending

    def snapshot(self) -> dict[str, Any]:
        recs = self.load_index().get("recordings") or {}
        counts = {"stored": 0, "pending": 0, "delivered": 0, "failed": 0, "retry": 0}
        last: Optional[dict[str, Any]] = None
        for item in recs.values():
            if not isinstance(item, dict):
                continue
            counts["stored"] += 1
            state = str(item.get("delivery") or "pending")
            if state in counts:
                counts[state] += 1
            if last is None or str(item.get("stored_at") or "") >= str(last.get("stored_at") or ""):
                last = {
                    "call_id": item.get("call_id"),
                    "delivery": state,
                    "stored_at": item.get("stored_at"),
                    "delivered_at": item.get("delivered_at"),
                }
        return {
            "dir": str(self.root),
            "retention_days": retention_days(),
            "bot": voicemail_bot(),
            "counts": counts,
            "last": last,
        }

    def store_upload(
        self,
        *,
        call_id: str,
        audio: bytes,
        filename: str,
        content_type: str,
        timestamp: str,
        duration_sec: Any,
        device_id: str,
        sha256: str = "",
        number: str = "",
    ) -> UploadResult:
        call_id = sanitize_call_id(call_id)
        if not audio:
            raise ValueError("recording is empty")
        if len(audio) > MAX_VOICEMAIL_BYTES:
            raise ValueError("recording is larger than 25 MiB")
        ext = extension_for(filename, content_type)
        digest = hashlib.sha256(audio).hexdigest()
        if sha256:
            if not SHA256_RE.fullmatch(sha256.strip()):
                raise ValueError("sha256 must be 64 hex characters")
            if sha256.strip().lower() != digest:
                raise ValueError("sha256 does not match the uploaded recording")
        duration_value: Optional[int]
        if duration_sec in (None, ""):
            duration_value = None
        else:
            duration_value = int(float(duration_sec))
            if duration_value < 0:
                raise ValueError("duration must be >= 0")

        with self._thread_lock:
            existing = self.get(call_id)
            if existing:
                delivery = existing.get("delivery")
                if deliver_enabled() and delivery_needs_retry(existing) and delivery != "pending":
                    existing["delivery"] = "retry"
                    existing["failure_kind"] = "temporary"
                    index = self.load_index()
                    index.setdefault("recordings", {})[call_id] = existing
                    self.save_index(index)
                    folder = self.recording_dir(call_id)
                    meta_path = folder / META_NAME
                    if meta_path.is_file() or folder.is_dir():
                        folder.mkdir(parents=True, exist_ok=True)
                        meta_path.write_text(json.dumps(existing, indent=2) + "\n", encoding="utf-8")
                    delivery = "retry"
                return UploadResult(
                    200,
                    {
                        "ok": True,
                        "duplicate": True,
                        "call_id": call_id,
                        "delivery": delivery,
                        "sha256": existing.get("sha256"),
                    },
                )
            self.ensure_root()
            folder = self.recording_dir(call_id)
            folder.mkdir(parents=True, exist_ok=True)
            stored_name = f"recording{ext}"
            audio_path = folder / stored_name
            tmp_path = folder / f".{stored_name}.tmp"
            tmp_path.write_bytes(audio)
            tmp_path.replace(audio_path)
            stored_at = utc_now()
            meta = {
                "call_id": call_id,
                "timestamp": (timestamp or stored_at).strip() or stored_at,
                "duration_sec": duration_value,
                "device_id": (device_id or "").strip(),
                "number": (number or "").strip(),
                "sha256": digest,
                "filename": stored_name,
                "bytes": len(audio),
                "content_type": (content_type or "").split(";", 1)[0].strip(),
                "stored_at": stored_at,
                "delivery": "pending" if deliver_enabled() else "stored",
                "attempts": 0,
                "path": str(audio_path),
            }
            (folder / META_NAME).write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8")
            index = self.load_index()
            index.setdefault("recordings", {})[call_id] = meta
            self.save_index(index)
            LOG.info(
                "voicemail stored call_id=%s bytes=%s sha256=%s delivery=%s",
                call_id,
                len(audio),
                digest,
                meta["delivery"],
            )
            return UploadResult(
                201,
                {
                    "ok": True,
                    "duplicate": False,
                    "call_id": call_id,
                    "delivery": meta["delivery"],
                    "sha256": digest,
                },
            )

    def mark(self, call_id: str, **fields: Any) -> Optional[dict[str, Any]]:
        with self._thread_lock:
            index = self.load_index()
            recs = index.setdefault("recordings", {})
            item = recs.get(call_id)
            if not isinstance(item, dict):
                return None
            item.update(fields)
            recs[call_id] = item
            self.save_index(index)
            folder = self.recording_dir(call_id)
            meta_path = folder / META_NAME
            if meta_path.is_file() or folder.is_dir():
                folder.mkdir(parents=True, exist_ok=True)
                meta_path.write_text(json.dumps(item, indent=2) + "\n", encoding="utf-8")
            return dict(item)

    def cleanup(self, now: Optional[float] = None) -> list[str]:
        """Delete recordings older than the retention window. Returns removed ids."""
        cutoff = (now if now is not None else time.time()) - retention_days() * 86400
        removed: list[str] = []
        with self._thread_lock:
            index = self.load_index()
            recs = index.setdefault("recordings", {})
            for call_id, item in list(recs.items()):
                stored_at = _parse_stored_at(item.get("stored_at") if isinstance(item, dict) else None)
                folder = self.recording_dir(str(call_id))
                mtime = folder.stat().st_mtime if folder.exists() else stored_at
                stamp = stored_at if stored_at is not None else mtime
                if stamp is None or stamp > cutoff:
                    continue
                if folder.exists():
                    shutil.rmtree(folder, ignore_errors=True)
                recs.pop(call_id, None)
                removed.append(str(call_id))
            if removed:
                self.save_index(index)
                LOG.info("voicemail retention removed %s", ", ".join(removed))
        # Drop orphan directories whose index row is already gone.
        if self.root.is_dir():
            for child in self.root.iterdir():
                if child.name in (INDEX_NAME, INDEX_NAME + ".tmp") or not child.is_dir():
                    continue
                if child.name in (self.load_index().get("recordings") or {}):
                    continue
                age_src = child.stat().st_mtime
                if age_src <= cutoff:
                    shutil.rmtree(child, ignore_errors=True)
                    if child.name not in removed:
                        removed.append(child.name)
        return removed


def stored_recording_problem(item: Mapping[str, Any]) -> Optional[str]:
    """Return a permanent file error, or None when the stored clip can be retried."""
    path = str(item.get("path") or "")
    if not path:
        return "recording file missing"
    audio = Path(path)
    if not audio.is_file():
        return "recording file missing"
    try:
        size = audio.stat().st_size
    except OSError:
        return "recording file unreadable"
    if size <= 0:
        return "recording file empty"
    try:
        with audio.open("rb") as handle:
            handle.read(1)
    except OSError:
        return "recording file unreadable"
    return None


def delivery_needs_retry(item: Mapping[str, Any]) -> bool:
    """True when this recording should still be attached."""
    state = str(item.get("delivery") or "pending")
    if state in ("pending", "retry"):
        return True
    if state != "failed":
        return False
    if str(item.get("failure_kind") or "") == "permanent":
        return False
    if str(item.get("last_error") or "") in PERMANENT_FILE_ERRORS:
        return False
    return stored_recording_problem(item) is None


def _parse_stored_at(raw: Any) -> Optional[float]:
    text = str(raw or "").strip()
    if not text:
        return None
    try:
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        return datetime.fromisoformat(text).timestamp()
    except ValueError:
        return None


def _loop_running() -> bool:
    try:
        asyncio.get_running_loop()
        return True
    except RuntimeError:
        return False


def parse_upload(
    headers: Mapping[str, str],
    body: bytes,
    device_id: str = "",
) -> dict[str, Any]:
    ctype = headers.get("content-type", "")
    fields: dict[str, str] = {}
    filename = headers.get("x-gsm-filename", "") or "recording.opus"
    file_ctype = ctype
    audio = body
    if "multipart/form-data" in ctype.lower():
        fields, audio, filename, file_ctype = parse_multipart(ctype, body)
    else:
        fields = {
            "call_id": headers.get("x-gsm-call-id", ""),
            "timestamp": headers.get("x-gsm-timestamp", ""),
            "duration_sec": headers.get("x-gsm-duration", "") or headers.get("x-gsm-duration-sec", ""),
            "device_id": headers.get("x-gsm-device-id", ""),
            "sha256": headers.get("x-gsm-sha256", ""),
            "number": headers.get("x-gsm-number", ""),
        }
        if not filename or filename == "recording.opus":
            try:
                ext = extension_for(filename, ctype)
                filename = f"recording{ext}"
            except ValueError:
                filename = filename or "recording.bin"
    call_id = (fields.get("call_id") or fields.get("callId") or "").strip()
    if not call_id:
        raise ValueError("call id required")
    return {
        "call_id": call_id,
        "audio": audio,
        "filename": filename,
        "content_type": file_ctype or ctype,
        "timestamp": (fields.get("timestamp") or fields.get("started_at") or "").strip(),
        "duration_sec": fields.get("duration_sec") or fields.get("duration") or "",
        "device_id": (fields.get("device_id") or device_id or "").strip(),
        "sha256": (fields.get("sha256") or "").strip(),
        "number": (fields.get("number") or "").strip(),
    }


def handle_upload(
    store: VoicemailStore,
    headers: Mapping[str, str],
    body: bytes,
    device_id: str = "",
) -> UploadResult:
    try:
        parsed = parse_upload(headers, body, device_id=device_id)
        result = store.store_upload(**parsed)
    except ValueError as exc:
        return UploadResult(400, {"ok": False, "error": str(exc)})
    store.cleanup()
    return result


async def run_grokcdp_attach(
    args: list[str],
    timeout_s: float,
    binary: Optional[str] = None,
) -> dict[str, Any]:
    """Run ``grokcdp attach …``. Never raises."""
    cmd = [binary or grokcdp_bin(), *args]
    t0 = time.monotonic()
    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=True,
        )
    except (FileNotFoundError, PermissionError) as exc:
        return {"rc": 127, "json": None, "ms": 0, "error": str(exc), "cmd": cmd}
    try:
        out_b, err_b = await asyncio.wait_for(proc.communicate(), timeout=timeout_s)
    except asyncio.TimeoutError:
        try:
            proc.kill()
        except ProcessLookupError:
            pass
        await proc.wait()
        return {
            "rc": 124,
            "json": None,
            "ms": int((time.monotonic() - t0) * 1000),
            "error": f"grokcdp attach timed out after {timeout_s:.1f}s",
            "cmd": cmd,
        }
    rc = proc.returncode if proc.returncode is not None else 1
    out = out_b.decode("utf-8", "replace")
    err = err_b.decode("utf-8", "replace").strip()
    parsed = _parse_json(out)
    error = None
    if rc != 0:
        error = (parsed or {}).get("error") if isinstance(parsed, dict) else None
        error = error or err or out.strip() or f"exit {rc}"
    return {
        "rc": rc,
        "json": parsed,
        "ms": int((time.monotonic() - t0) * 1000),
        "error": error,
        "cmd": cmd,
    }


def _parse_json(text: str) -> Optional[dict[str, Any]]:
    text = (text or "").strip()
    if not text:
        return None
    try:
        val = json.loads(text)
        return val if isinstance(val, dict) else {"value": val}
    except json.JSONDecodeError:
        for line in reversed(text.splitlines()):
            line = line.strip()
            if line.startswith("{"):
                try:
                    val = json.loads(line)
                    return val if isinstance(val, dict) else None
                except json.JSONDecodeError:
                    continue
    return None


def attach_argv(bot: str, path: str, text: str) -> list[str]:
    return ["attach", bot, path, "--text", text, "--json"]


async def deliver_one(
    store: VoicemailStore,
    call_id: str,
    runner: Optional[Callable[..., Any]] = None,
) -> dict[str, Any]:
    item = store.get(call_id)
    if not item:
        return {"ok": False, "error": "missing", "call_id": call_id}
    if item.get("delivery") == "delivered":
        return {"ok": True, "duplicate": True, "call_id": call_id, "delivery": "delivered"}
    path = str(item.get("path") or "")
    problem = stored_recording_problem(item)
    if problem:
        store.mark(
            call_id,
            delivery="failed",
            failure_kind="permanent",
            last_error=problem,
        )
        LOG.error("voicemail delivery %s call_id=%s path=%s", problem, call_id, path)
        return {"ok": False, "error": problem, "call_id": call_id, "retry": False}
    bot = voicemail_bot()
    text = caption_for(item)
    argv = attach_argv(bot, path, text)
    attempts = int(item.get("attempts") or 0) + 1
    store.mark(call_id, delivery="retry", attempts=attempts, last_attempt_at=utc_now())
    LOG.info("voicemail attach start call_id=%s bot=%s attempt=%s", call_id, bot, attempts)
    run = runner or run_grokcdp_attach
    result = run(argv, attach_timeout_s())
    if asyncio.iscoroutine(result):
        result = await result
    rc = int(result.get("rc") if result.get("rc") is not None else 1)
    if rc == 0:
        store.mark(
            call_id,
            delivery="delivered",
            delivered_at=utc_now(),
            last_error=None,
            last_attach=result.get("json"),
        )
        LOG.info("voicemail delivered call_id=%s bot=%s ms=%s", call_id, bot, result.get("ms"))
        return {"ok": True, "call_id": call_id, "delivery": "delivered", "attach": result}
    error = str(result.get("error") or f"exit {rc}")
    # Keep retrying attach failures for the retention window. A later hub
    # restart, grokcdp install, or the end of a live call can still succeed.
    retryable = True
    state = "retry"
    store.mark(
        call_id,
        delivery=state,
        failure_kind="temporary",
        last_error=error,
        last_rc=rc,
    )
    LOG.warning(
        "voicemail attach failed call_id=%s rc=%s retry=%s error=%s",
        call_id,
        rc,
        retryable,
        error,
    )
    return {
        "ok": False,
        "call_id": call_id,
        "delivery": state,
        "rc": rc,
        "error": error,
        "retry": retryable,
    }


def backoff_for_attempt(attempts: int) -> float:
    if attempts <= 0:
        return DELIVER_BACKOFF_S[0]
    index = min(attempts - 1, len(DELIVER_BACKOFF_S) - 1)
    return DELIVER_BACKOFF_S[index]


def retry_delay_remaining(item: Mapping[str, Any], now: Optional[float] = None) -> float:
    """Seconds still to wait before the next attach attempt."""
    attempts = int(item.get("attempts") or 0)
    if str(item.get("delivery") or "") != "retry" or attempts <= 0:
        return 0.0
    delay = backoff_for_attempt(attempts)
    last = _parse_stored_at(item.get("last_attempt_at"))
    if last is None:
        return delay
    elapsed = (now if now is not None else time.time()) - last
    return max(0.0, delay - elapsed)


class VoicemailService:
    """Store plus a background delivery loop."""

    def __init__(self, store: Optional[VoicemailStore] = None) -> None:
        self.store = store or VoicemailStore()
        self._queue: Optional[asyncio.Queue[str]] = None
        self._task: Optional[asyncio.Task] = None
        self._runner: Optional[Callable[..., Any]] = None
        self._event_loop: Optional[asyncio.AbstractEventLoop] = None

    def set_runner(self, runner: Optional[Callable[..., Any]]) -> None:
        self._runner = runner

    def snapshot(self) -> dict[str, Any]:
        return self.store.snapshot()

    def handle_http(
        self,
        headers: Mapping[str, str],
        body: bytes,
        device_id: str = "",
    ) -> UploadResult:
        result = handle_upload(self.store, headers, body, device_id=device_id)
        if result.status in (200, 201) and result.body.get("ok"):
            call_id = str(result.body.get("call_id") or "")
            delivery = result.body.get("delivery")
            if call_id and deliver_enabled():
                item = self.store.get(call_id) or {}
                if delivery_needs_retry(item) or delivery in ("pending", "retry", None):
                    self.enqueue(call_id)
        return result

    def enqueue(self, call_id: str) -> None:
        queue = self._queue
        loop = self._event_loop
        if queue is None or loop is None:
            LOG.info("voicemail queued until delivery loop starts call_id=%s", call_id)
            return
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        try:
            if running is loop:
                queue.put_nowait(call_id)
            else:
                loop.call_soon_threadsafe(queue.put_nowait, call_id)
        except Exception:
            LOG.warning("voicemail queue rejected call_id=%s", call_id)

    def recover_pending(self) -> None:
        self.store.cleanup()
        if not deliver_enabled():
            return
        for item in self.store.list_pending():
            call_id = str(item.get("call_id") or "")
            if not call_id:
                continue
            if item.get("delivery") == "failed":
                self.store.mark(call_id, delivery="retry", failure_kind="temporary")
            self.enqueue(call_id)

    async def start(self) -> None:
        loop = asyncio.get_running_loop()
        if self._task is not None and not self._task.done() and self._event_loop is loop:
            return
        if self._task is not None and not self._task.done():
            await self.stop()
        self._event_loop = loop
        self._queue = asyncio.Queue()
        self.recover_pending()
        self._task = asyncio.create_task(self._deliver_loop(), name="voicemail-deliver")

    async def stop(self) -> None:
        task = self._task
        self._task = None
        self._queue = None
        self._event_loop = None
        if task is not None:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass

    async def _deliver_loop(self) -> None:
        while True:
            queue = self._queue
            if queue is None:
                return
            try:
                call_id = await asyncio.wait_for(queue.get(), timeout=30.0)
            except asyncio.TimeoutError:
                self.store.cleanup()
                for item in self.store.list_pending():
                    pending_id = str(item.get("call_id") or "")
                    if not pending_id:
                        continue
                    if item.get("delivery") == "failed":
                        self.store.mark(pending_id, delivery="retry", failure_kind="temporary")
                    self.enqueue(pending_id)
                continue
            item = self.store.get(call_id) or {}
            delay = retry_delay_remaining(item)
            if delay > 0:
                LOG.info("voicemail retry wait call_id=%s delay=%.1fs", call_id, delay)
                await asyncio.sleep(delay)
            result = await deliver_one(self.store, call_id, runner=self._runner)
            if result.get("retry"):
                self.enqueue(call_id)


SERVICE = VoicemailService()
