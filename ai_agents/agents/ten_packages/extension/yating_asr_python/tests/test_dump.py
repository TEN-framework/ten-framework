import asyncio
from unittest.mock import AsyncMock

import pytest

from .mock import audio_frame, make_extension


@pytest.mark.asyncio
async def test_raw_ingress_is_dumped_once_and_protocol_eof_is_not_dumped():
    extension, client = make_extension()
    extension.audio_dumper = AsyncMock()
    payload = bytes(range(256)) * 8
    frame = audio_frame(payload)

    await extension.on_audio_frame(extension.ten_env, frame)
    extension.audio_dumper.push_bytes.assert_awaited_once_with(payload)

    # The EOF is a protocol frame sent by finalize, never raw PCM dump data.
    extension._pending_audio.extend(payload)
    task = asyncio.create_task(extension.finalize(None))
    while b"" not in client.sent:
        await asyncio.sleep(0)
    extension._turn_saw_final = True
    extension._finalize_saw_eof = True
    extension._finalize_progress.set()
    await task
    extension.audio_dumper.push_bytes.assert_awaited_once()


@pytest.mark.asyncio
async def test_dump_configuration_writes_raw_pcm_and_disabled_mode_does_not(
    tmp_path,
):
    extension, _ = make_extension()
    await extension._start_dumper()
    assert extension.audio_dumper is None

    extension.config.dump = True
    extension.config.dump_path = str(tmp_path)
    payload = bytes(range(64)) * 5

    await extension._start_dumper()
    assert extension.audio_dumper is not None
    await extension.on_audio_frame(extension.ten_env, audio_frame(payload))
    await extension._stop_dumper()

    assert (tmp_path / "yating_asr_input.pcm").read_bytes() == payload
