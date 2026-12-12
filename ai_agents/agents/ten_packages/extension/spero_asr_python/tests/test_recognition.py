"""WebSocket client recognition tests for Spero ASR."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from spero_asr_python.config import SperoASRConfig
from spero_asr_python.recognition import (
    SperoASRConnectionError,
    SperoASRRecognition,
    SperoASRRecognitionCallback,
)
from websockets.exceptions import ConnectionClosed, InvalidStatus
from websockets.frames import Close
from websockets.protocol import State


class FakeWebSocket:
    def __init__(self, messages: list[str], close_exc: Exception | None = None):
        self._messages = list(messages)
        self._close_exc = close_exc
        self.sent: list[bytes | str] = []
        self.state = State.OPEN
        self.closed = False

    async def recv(self) -> str:
        if self._messages:
            return self._messages.pop(0)
        raise RuntimeError("No messages queued")

    async def send(self, data: bytes | str) -> None:
        self.sent.append(data)

    async def close(self) -> None:
        self.closed = True
        self.state = State.CLOSED

    def __aiter__(self):
        return self

    async def __anext__(self) -> str:
        if self._messages:
            return self._messages.pop(0)
        if self._close_exc is not None:
            raise self._close_exc
        raise StopAsyncIteration


def _make_config() -> SperoASRConfig:
    config = SperoASRConfig(
        params={
            "api_key": "spero-test-key",
            "model": "odesa-1-pro",
            "language": "en",
            "zero_data_retention": True,
        }
    )
    config.apply_defaults()
    return config


def _make_callback() -> MagicMock:
    cb = MagicMock(spec=SperoASRRecognitionCallback)
    cb.on_open = AsyncMock()
    cb.on_partial_result = AsyncMock()
    cb.on_final_result = AsyncMock()
    cb.on_usage = AsyncMock()
    cb.on_session_summary = AsyncMock()
    cb.on_error = AsyncMock()
    cb.on_close = AsyncMock()
    return cb


def test_start_connects_with_bearer_header_and_dispatches_events():
    async def _run():
        fake_ws = FakeWebSocket(
            messages=[
                json.dumps({"type": "ready"}),
                json.dumps(
                    {
                        "type": "partial",
                        "text": "hello",
                        "stable": True,
                        "audio_s": 0.32,
                        "latency_ms": 95,
                    }
                ),
                json.dumps(
                    {
                        "type": "final",
                        "turn_id": 1,
                        "text": "hello world",
                        "audio_s": 0.96,
                        "total_audio_s": 0.96,
                        "latency_ms": 140,
                    }
                ),
                json.dumps({"type": "usage", "audio_s": 0.96}),
                json.dumps({"type": "session_summary", "total_audio_s": 0.96}),
            ]
        )
        cb = _make_callback()
        timeline = MagicMock()
        recognition = SperoASRRecognition(
            config=_make_config(),
            audio_timeline=timeline,
            ten_env=MagicMock(),
            callback=cb,
        )

        with patch(
            "spero_asr_python.recognition.websockets.connect",
            new=AsyncMock(return_value=fake_ws),
        ) as mock_connect:
            await recognition.start()
            await asyncio.sleep(0.05)

            connect_url = mock_connect.await_args.args[0]
            headers = mock_connect.await_args.kwargs["additional_headers"]
            assert "api_key" not in connect_url
            assert headers["Authorization"] == "Bearer spero-test-key"
            assert headers["X-Data-Retention"] == "zero"

            cb.on_open.assert_awaited_once()
            cb.on_partial_result.assert_awaited_once()
            cb.on_final_result.assert_awaited_once()
            cb.on_usage.assert_awaited_once()
            cb.on_session_summary.assert_awaited_once()
            cb.on_close.assert_awaited_once()

    asyncio.run(_run())


def test_send_audio_flush_and_stop():
    async def _run():
        cb = _make_callback()
        timeline = MagicMock()
        recognition = SperoASRRecognition(
            config=_make_config(),
            audio_timeline=timeline,
            ten_env=MagicMock(),
            callback=cb,
        )
        fake_ws = FakeWebSocket(messages=[])
        recognition.websocket = fake_ws
        recognition.is_started = True
        recognition.ready_event.set()

        # 320 bytes of 16 kHz mono PCM16 == 10 ms
        pcm = b"\x00\x01" * 160
        await recognition.send_audio_frame(pcm)
        timeline.add_user_audio.assert_called_once_with(10)
        assert fake_ws.sent[0] == pcm

        await recognition.send_flush()
        assert json.loads(fake_ws.sent[1]) == {"type": "flush"}

        recognition.final_payload = {"type": "final", "text": "done"}
        recognition.flush_event.set()
        payload = await recognition.wait_for_flush(100)
        assert payload == {"type": "final", "text": "done"}

        await recognition.close()
        assert json.loads(fake_ws.sent[2]) == {"type": "stop"}
        assert fake_ws.closed is True

    asyncio.run(_run())


def test_invalid_status_raises_connection_error():
    async def _run():
        cb = _make_callback()
        recognition = SperoASRRecognition(
            config=_make_config(),
            audio_timeline=MagicMock(),
            ten_env=MagicMock(),
            callback=cb,
        )
        response = SimpleNamespace(status_code=401, headers={})
        exc = InvalidStatus(response)
        with patch(
            "spero_asr_python.recognition.websockets.connect",
            new=AsyncMock(side_effect=exc),
        ):
            with pytest.raises(SperoASRConnectionError) as caught:
                await recognition.start()
            assert caught.value.status_code == 401

    asyncio.run(_run())


def test_close_code_is_forwarded_to_on_close():
    async def _run():
        close_exc = ConnectionClosed(Close(4401, "Unauthorized"), None)
        fake_ws = FakeWebSocket(
            messages=[json.dumps({"type": "ready"})],
            close_exc=close_exc,
        )
        cb = _make_callback()
        recognition = SperoASRRecognition(
            config=_make_config(),
            audio_timeline=MagicMock(),
            ten_env=MagicMock(),
            callback=cb,
        )
        with patch(
            "spero_asr_python.recognition.websockets.connect",
            new=AsyncMock(return_value=fake_ws),
        ):
            await recognition.start()
            await asyncio.sleep(0.05)

        cb.on_close.assert_awaited_once_with(4401, "Unauthorized")

    asyncio.run(_run())
