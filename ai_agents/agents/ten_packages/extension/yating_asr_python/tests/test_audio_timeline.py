import asyncio
from unittest.mock import AsyncMock, patch

import pytest

from .mock import FakeYatingClient, audio_frame, make_extension


class _ConnectableClient(FakeYatingClient):
    def __init__(self, _config):
        super().__init__()

    async def connect(self):
        return None

    async def receive_event(self):
        await asyncio.Future()


@pytest.mark.asyncio
async def test_timestamps_remain_continuous_across_connections():
    extension, _ = make_extension()
    assert await extension.send_audio(
        audio_frame(bytes(2000), session_id="session"), "session"
    )
    first_connection_duration = (
        extension.audio_timeline.total_user_audio_duration
    )
    assert first_connection_duration == 62

    await extension.stop_connection()
    extension._emit_connection_transition = AsyncMock()
    with patch(
        "yating_asr_python.extension.YatingASRClient",
        _ConnectableClient,
    ):
        await extension.start_connection()

    assert extension._connection_origin_ms == first_connection_duration
    assert await extension.send_audio(
        audio_frame(bytes(2000), session_id="session"), "session"
    )
    await extension._on_vendor_event(
        {
            "pipe": {
                "asr_sentence": "第二條連線",
                "asr_final": True,
                "asr_begin_time": 0,
                "asr_end_time": 0.062,
            }
        },
        extension._connection_epoch,
    )

    result = extension.send_asr_result.await_args.args[0]
    assert result.start_ms == first_connection_duration
    assert result.duration_ms == 62
    assert extension.audio_timeline.total_user_audio_duration == 125

    await extension.stop_connection()
