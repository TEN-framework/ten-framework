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
    extension._turn_audio_bytes = len(payload)
    task = asyncio.create_task(extension.finalize(None))
    while b"" not in client.sent:
        await asyncio.sleep(0)
    extension._turn_saw_final = True
    extension._finalize_saw_eof = True
    extension._finalize_progress.set()
    await task
    extension.audio_dumper.push_bytes.assert_awaited_once()
