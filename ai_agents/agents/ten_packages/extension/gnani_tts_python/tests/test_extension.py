import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from ten_ai_base.message import TTSAudioEndReason
from ten_ai_base.struct import TTSTextInput

from gnani_tts_python.extension import GnaniTTSExtension


@pytest.mark.anyio
async def test_flush_during_audio_start_emits_one_interrupted_end():
    extension = GnaniTTSExtension("gnani")
    extension.config = SimpleNamespace(
        sample_rate=24000,
        channels=1,
        sample_width=2,
        dump=False,
    )
    extension._ensure_client = AsyncMock()
    extension._close_client = AsyncMock()
    extension._flush_recorder = AsyncMock()
    extension.send_tts_audio_data = AsyncMock()
    extension.send_tts_ttfb_metrics = AsyncMock()
    extension.send_tts_audio_end = AsyncMock()
    extension.send_usage_metrics = AsyncMock()
    extension.finish_request = AsyncMock()

    start_entered = asyncio.Event()
    release_start = asyncio.Event()

    async def send_start(**_kwargs):
        start_entered.set()
        await release_start.wait()

    extension.send_tts_audio_start = send_start

    async def synthesize(_text):
        if extension.client.before_send is not None:
            extension.client.before_send()
        yield {"type": "audio", "audio": b"\x00\x01"}

    extension.client = SimpleNamespace(
        ws=object(), before_send=None, synthesize=synthesize
    )

    request_task = asyncio.create_task(
        extension.request_tts(
            TTSTextInput(request_id="req", text="hello", text_input_end=True)
        )
    )
    await start_entered.wait()

    cancel_task = asyncio.create_task(extension.cancel_tts())
    await asyncio.sleep(0)
    release_start.set()
    await asyncio.gather(request_task, cancel_task)

    extension.send_tts_audio_end.assert_awaited_once()
    assert (
        extension.send_tts_audio_end.await_args.kwargs["reason"]
        == TTSAudioEndReason.INTERRUPTED
    )
    extension.send_tts_ttfb_metrics.assert_not_awaited()
