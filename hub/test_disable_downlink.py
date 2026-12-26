#!/usr/bin/env python3
"""GSM2COMPUTER_DISABLE_DOWNLINK: default sends, 1 records without WS frames."""
from __future__ import annotations

import array
import asyncio
import json
import os
import unittest
from unittest.mock import patch

import hub
from call_slot import CallSlot
from ws_backpressure import DownlinkSendGuard, reconnect_should_supersede


def _ws_text(frame: bytes) -> str:
    assert frame[0] == 0x81
    if frame[1] < 126:
        n = frame[1]
        return frame[2 : 2 + n].decode()
    n = int.from_bytes(frame[2:4], "big")
    return frame[4 : 4 + n].decode()


class _Stdout:
    def __init__(self, chunks: list[bytes]) -> None:
        self.chunks = list(chunks)

    async def readexactly(self, n: int) -> bytes:
        if not self.chunks:
            raise asyncio.IncompleteReadError(b"", n)
        chunk = self.chunks.pop(0)
        if len(chunk) != n:
            raise AssertionError((len(chunk), n))
        return chunk


class _Writer:
    def __init__(self, buffered: int = 0) -> None:
        self.sent: list[bytes] = []
        self._buffered = buffered

    def write(self, data: bytes) -> None:
        self.sent.append(data)

    def is_closing(self) -> bool:
        return False

    def get_extra_info(self, key: str) -> None:
        return None

    @property
    def transport(self) -> object:
        buffered = self._buffered
        return type("T", (), {"get_write_buffer_size": staticmethod(lambda: buffered)})()


class _Tap:
    def __init__(self) -> None:
        self.call_id = "phone-dl"
        self.meta: dict[str, object] = {}
        self.phone: list[tuple[bytes, int]] = []
        self.downlink: list[tuple[str, bytes, int]] = []

    def write_s16(self, name: str, pcm: bytes, rate: int, channels: int = 1) -> None:
        self.downlink.append((name, pcm, rate))

    def write_phone_downlink(self, pcm: bytes, rate: int) -> None:
        self.phone.append((pcm, rate))


def _bus_chunk(rate: int, sample: int = 12000) -> bytes:
    n = rate // 50
    frame = array.array("h", [sample, sample] * n)
    return frame.tobytes()


class DisableDownlinkFlagTests(unittest.TestCase):
    def test_default_and_falsey_values_keep_send_on(self) -> None:
        for raw in (None, "", "0", "false", "no", "off"):
            env = {}
            if raw is not None:
                env["GSM2COMPUTER_DISABLE_DOWNLINK"] = raw
            with self.subTest(raw=raw), patch.dict(os.environ, env, clear=False):
                if raw is None:
                    os.environ.pop("GSM2COMPUTER_DISABLE_DOWNLINK", None)
                self.assertTrue(hub.downlink_send_enabled())

    def test_truthy_values_disable_send(self) -> None:
        for raw in ("1", "true", "yes", "on"):
            with self.subTest(raw=raw), patch.dict(
                os.environ, {"GSM2COMPUTER_DISABLE_DOWNLINK": raw}
            ):
                self.assertFalse(hub.downlink_send_enabled())

    def test_session_updated_reports_the_flag(self) -> None:
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("GSM2COMPUTER_DISABLE_DOWNLINK", None)
            on = hub.session_description("s1", loopback=False, e2e=False)
        self.assertTrue(on["session"]["downlink"])
        with patch.dict(os.environ, {"GSM2COMPUTER_DISABLE_DOWNLINK": "1"}):
            off = hub.session_description("s1", loopback=False, e2e=False)
        self.assertFalse(off["session"]["downlink"])


class DisableDownlinkPumpTests(unittest.IsolatedAsyncioTestCase):
    async def _run(
        self, chunks: int, *, disable: str | None, tone: str | None = None, buffered: int = 0
    ) -> tuple[hub.PipewireBridge, _Writer, _Tap, dict]:
        tap = _Tap()
        bridge = hub.PipewireBridge("sink", "mon", 8000, tap=tap)
        writer = _Writer(buffered=buffered)
        bridge._record = type(
            "Rec", (), {"stdout": _Stdout([_bus_chunk(8000)] * chunks), "returncode": 0}
        )()
        bridge._out_writer = writer
        env: dict[str, str] = {}
        if disable is not None:
            env["GSM2COMPUTER_DISABLE_DOWNLINK"] = disable
        if tone is not None:
            env["GSM2COMPUTER_TEST_TONE"] = tone
        previous = hub.open_call_tap
        hub.open_call_tap = {"id": tap.call_id, "dir": "/tmp/phone-dl", "meta": {}}
        try:
            with patch.dict(os.environ, env, clear=False):
                os.environ.pop("GSM2COMPUTER_DISABLE_DOWNLINK", None)
                os.environ.pop("GSM2COMPUTER_TEST_TONE", None)
                if disable is not None:
                    os.environ["GSM2COMPUTER_DISABLE_DOWNLINK"] = disable
                if tone is not None:
                    os.environ["GSM2COMPUTER_TEST_TONE"] = tone
                await bridge._pump_out()
                snap = bridge.downlink_snapshot()
        finally:
            hub.open_call_tap = previous
        return bridge, writer, tap, snap

    def _events(self, writer: _Writer) -> list[dict]:
        return [json.loads(_ws_text(frame)) for frame in writer.sent]

    async def test_default_sends_downlink_frames(self) -> None:
        bridge, writer, tap, snap = await self._run(3, disable=None)
        events = self._events(writer)
        self.assertEqual([e["seq"] for e in events], [1, 2, 3])
        self.assertTrue(all(e["type"] == "response.output_audio.delta" for e in events))
        self.assertEqual(bridge.dl_sent, 3)
        self.assertEqual(len(tap.phone), 3)
        self.assertEqual(len(tap.downlink), 3)
        self.assertTrue(snap["downlink_send"])

    async def test_disabled_records_and_sends_nothing(self) -> None:
        with self.assertLogs("gsm2computer-hub", level="INFO") as logs:
            bridge, writer, tap, snap = await self._run(3, disable="1")
        self.assertEqual(writer.sent, [])
        self.assertEqual(bridge.dl_sent, 0)
        self.assertEqual(bridge.dl_seq, 0)
        self.assertEqual(len(tap.phone), 3)
        self.assertEqual(len(tap.downlink), 3)
        self.assertGreater(bridge.downlink_energy_ticks, 0)
        self.assertFalse(snap["downlink_send"])
        self.assertEqual(snap["stalled_s"], 0.0)
        self.assertIsNone(bridge.downlink_guard.dead_reason())
        self.assertIn("downlink send disabled", "\n".join(logs.output))

    async def test_disabled_skips_test_tone_frames(self) -> None:
        _bridge, writer, tap, _snap = await self._run(3, disable="1", tone="1")
        self.assertEqual(writer.sent, [])
        self.assertNotIn("test_tone", tap.meta)
        self.assertEqual(len(tap.phone), 3)
        pcm = tap.phone[0][0]
        samples = array.array("h", pcm)
        self.assertGreater(min(samples), 8000)

    async def test_disabled_does_not_abort_on_a_stuck_socket_buffer(self) -> None:
        # A live call with send on would treat a 45 s unsent buffer as dead.
        # With send off the pump never observes that buffer.
        bridge, writer, tap, _snap = await self._run(4, disable="1", buffered=50_000)
        self.assertEqual(writer.sent, [])
        self.assertEqual(bridge.downlink_guard.buffered, 0)
        self.assertIsNone(bridge.downlink_guard.dead_reason())
        self.assertEqual(len(tap.phone), 4)

    async def test_uplink_offer_still_queues_when_downlink_is_off(self) -> None:
        bridge = hub.PipewireBridge("sink", "mon", 8000)
        bridge._uplink_q = asyncio.Queue(maxsize=4)
        with patch.dict(os.environ, {"GSM2COMPUTER_DISABLE_DOWNLINK": "1"}):
            bridge.offer_uplink(b"\x00\x10" * 8, "audio/pcm", 8000)
        self.assertEqual(bridge._uplink_q.qsize(), 1)
        self.assertEqual(bridge.uplink_dropped, 0)


class DisableDownlinkWatchdogTests(unittest.TestCase):
    def test_health_call_snapshot_reports_downlink_send(self) -> None:
        slot = CallSlot()
        slot.claim("/")
        bridge = hub.PipewireBridge("sink", "mon", 8000)
        slot.downlink_probe = bridge.downlink_snapshot
        with patch.dict(os.environ, {"GSM2COMPUTER_DISABLE_DOWNLINK": "1"}):
            snap = slot.snapshot()
        self.assertFalse(snap["downlink_send"])
        self.assertEqual(snap["downlink_stalled_s"], 0.0)
        slot.release()

    def test_idle_downlink_guard_is_not_dead(self) -> None:
        guard = DownlinkSendGuard(dead_s=0.01)
        self.assertIsNone(guard.dead_reason())
        self.assertFalse(
            reconnect_should_supersede(
                {"busy": True, "e2e": False, "last_ws_s": 0.1, "downlink_stalled_s": 0.0}
            )
        )


if __name__ == "__main__":
    unittest.main()
