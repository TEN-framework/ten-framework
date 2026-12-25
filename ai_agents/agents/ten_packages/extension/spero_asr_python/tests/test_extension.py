"""Extension lifecycle and ASRResult mapping tests for Spero ASR."""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from spero_asr_python.config import SperoASRConfig
from spero_asr_python.extension import SperoASRExtension
from spero_asr_python.recognition import SperoASRConnectionError
from ten_ai_base.dumper import Dumper


class FakeFrame:
    def __init__(self, payload: bytes):
        self.payload = bytearray(payload)

    def lock_buf(self):
        return self.payload

    def unlock_buf(self, _buf):
        return None


def _make_extension() -> SperoASRExtension:
    ext = SperoASRExtension("spero_asr_python")
    ext.ten_env = MagicMock()
    ext.config = SperoASRConfig(
        params={"api_key": "spero-test-key", "language": "en"}
    )
    ext.config.apply_defaults()
    ext.send_asr_result = AsyncMock()
    ext.send_asr_error = AsyncMock()
    ext.send_asr_finalize_end = AsyncMock()
    ext.send_connect_delay_metrics = AsyncMock()
    return ext


def test_vendor_and_audio_format_properties():
    ext = _make_extension()
    assert ext.vendor() == "spero"
    assert ext.input_audio_sample_rate() == 16000
    assert ext.input_audio_channels() == 1
    assert ext.input_audio_sample_width() == 2


def test_on_init_invalid_config_emits_fatal_error():
    async def _run():
        ext = SperoASRExtension("spero_asr_python")
        ten_env = MagicMock()
        ten_env.get_property_to_json = AsyncMock(
            return_value=(json.dumps({"params": {"api_key": ""}}), None)
        )
        ext.send_asr_error = AsyncMock()

        await ext.on_init(ten_env)

        assert ext._init_failed is True
        error = ext.send_asr_error.await_args.args[0]
        assert error.code == -1000

    asyncio.run(_run())


def test_partial_and_final_result_mapping():
    async def _run():
        ext = _make_extension()
        ext.metadata = {"session_id": "sess-1", "turn_id": 2}

        await ext.on_partial_result(
            {
                "type": "partial",
                "text": "good morn",
                "stable": True,
                "audio_s": 0.64,
                "latency_ms": 80,
            }
        )
        partial = ext.send_asr_result.await_args.args[0]
        assert partial.text == "good morn"
        assert partial.final is False
        assert partial.start_ms == 0
        assert partial.duration_ms == 640
        assert partial.language == "en-US"
        assert partial.metadata["session_id"] == "sess-1"
        assert partial.metadata["asr_info"]["vendor"] == "spero"
        assert partial.metadata["asr_info"]["stable"] is True
        assert partial.metadata["asr_info"]["latency_ms"] == 80

        await ext.on_final_result(
            {
                "type": "final",
                "turn_id": 1,
                "text": "good morning",
                "audio_s": 1.0,
                "total_audio_s": 1.0,
                "latency_ms": 110,
            }
        )
        final = ext.send_asr_result.await_args.args[0]
        assert final.text == "good morning"
        assert final.final is True
        assert final.start_ms == 0
        assert final.duration_ms == 1000
        assert final.metadata["asr_info"]["turn_id"] == 1
        assert final.metadata["asr_info"]["model"] == "odesa-1-pro"

    asyncio.run(_run())


def test_finalize_sends_flush_and_finalize_end():
    async def _run():
        ext = _make_extension()
        ext.recognition = MagicMock()
        ext.recognition.is_connected.return_value = True
        ext.recognition.send_flush = AsyncMock()
        ext.recognition.wait_for_flush = AsyncMock(
            return_value={"type": "final", "text": "done"}
        )

        await ext.finalize("sess-1")

        ext.recognition.send_flush.assert_awaited_once()
        ext.recognition.wait_for_flush.assert_awaited_once()
        ext.send_asr_finalize_end.assert_awaited_once()
        assert ext.last_finalize_timestamp == 0

    asyncio.run(_run())


def test_finalize_when_disconnected_still_emits_finalize_end():
    async def _run():
        ext = _make_extension()
        ext.recognition = MagicMock()
        ext.recognition.is_connected.return_value = False

        await ext.finalize("sess-1")

        ext.send_asr_finalize_end.assert_awaited_once()
        ext.recognition.send_flush.assert_not_called()

    asyncio.run(_run())


@pytest.mark.parametrize("close_code", [4400, 4401, 4402])
def test_fatal_close_codes_stop_reconnect(close_code):
    async def _run():
        ext = _make_extension()
        ext._handle_reconnect = AsyncMock()

        await ext.on_close(close_code, "fatal close")

        error = ext.send_asr_error.await_args.args[0]
        vendor_info = ext.send_asr_error.await_args.args[1]
        assert error.code == -1000
        assert vendor_info.vendor == "spero"
        assert vendor_info.code == str(close_code)
        assert ext._stop_requested is True
        ext._handle_reconnect.assert_not_awaited()

    asyncio.run(_run())


@pytest.mark.parametrize("close_code", [4429, 4503])
def test_retryable_close_codes_trigger_reconnect(close_code):
    async def _run():
        ext = _make_extension()
        ext._handle_reconnect = AsyncMock()

        await ext.on_close(close_code, "rate limited")

        ext._handle_reconnect.assert_awaited_once()

    asyncio.run(_run())


def test_start_connection_auth_error_does_not_reconnect():
    async def _run():
        ext = _make_extension()
        ext._handle_reconnect = AsyncMock()

        with patch.object(
            ext,
            "_connect_recognition",
            new=AsyncMock(
                side_effect=SperoASRConnectionError(401, "Unauthorized")
            ),
        ):
            await ext.start_connection()

        error = ext.send_asr_error.await_args.args[0]
        assert error.code == -1000
        ext._handle_reconnect.assert_not_awaited()

    asyncio.run(_run())


def test_send_audio_writes_dump_and_sends_frame(tmp_path):
    async def _run():
        ext = _make_extension()
        dump_path = Path(tmp_path) / "dump.pcm"
        ext.audio_dumper = Dumper(str(dump_path))
        await ext.audio_dumper.start()
        ext.recognition = MagicMock()
        ext.recognition.is_connected.return_value = True
        ext.recognition.send_audio_frame = AsyncMock()

        payload = b"\x01\x02\x03\x04" * 80
        ok = await ext.send_audio(FakeFrame(payload), None)

        assert ok is True
        ext.recognition.send_audio_frame.assert_awaited_once_with(payload)
        await ext.audio_dumper.stop()
        assert dump_path.read_bytes() == payload

    asyncio.run(_run())


def test_on_open_emits_connect_delay_metrics():
    async def _run():
        ext = _make_extension()
        ext.reconnect_manager = MagicMock()
        ext.connection_start_timestamp = int(time.time() * 1000) - 50

        await ext.on_open()

        ext.send_connect_delay_metrics.assert_awaited_once()
        assert ext.send_connect_delay_metrics.await_args.args[0] >= 30
        ext.reconnect_manager.mark_connection_successful.assert_called_once()

    asyncio.run(_run())
