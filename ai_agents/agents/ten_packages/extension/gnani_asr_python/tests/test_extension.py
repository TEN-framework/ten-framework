import asyncio
from unittest.mock import AsyncMock

import pytest

from gnani_asr_python.extension import GnaniASRExtension


@pytest.mark.anyio
async def test_reconnect_loop_keeps_retrying_until_connected(monkeypatch):
    extension = GnaniASRExtension("gnani")
    extension._stopping = False
    attempts = 0

    async def no_sleep(_delay):
        return None

    async def start_connection():
        nonlocal attempts
        attempts += 1

    monkeypatch.setattr(asyncio, "sleep", no_sleep)
    extension.start_connection = start_connection
    extension.is_connected = lambda: attempts >= 6

    await extension._reconnect_loop()

    assert attempts == 6


@pytest.mark.anyio
async def test_disconnected_finalize_drops_pending_audio():
    extension = GnaniASRExtension("gnani")
    extension.connected = False
    extension.client = None
    extension._audio_buffer.extend(b"partial")
    extension.buffered_frames.put_nowait(
        type("BufferedFrame", (), {"get_buf": lambda self: b"queued"})()
    )
    extension.buffered_frames_size = len(b"queued")
    extension.send_asr_finalize_end = AsyncMock()

    await extension.finalize(None)

    assert not extension._audio_buffer
    assert extension.buffered_frames.empty()
    assert extension.buffered_frames_size == 0
    extension.send_asr_finalize_end.assert_awaited_once()
