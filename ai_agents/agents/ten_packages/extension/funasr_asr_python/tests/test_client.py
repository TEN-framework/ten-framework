#
# This file is part of TEN Framework, an open source project.
# Licensed under the Apache License, Version 2.0.
#

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import numpy as np
import pytest

from funasr_asr_python.funasr_client import FunASRClient


def pcm_samples(count: int) -> bytes:
    return np.ones(count, dtype=np.int16).tobytes()


@pytest.fixture
def client() -> FunASRClient:
    result_callback = AsyncMock()
    instance = FunASRClient(
        sample_rate=10,
        on_result_callback=result_callback,
    )
    instance.model = MagicMock()
    instance.model.generate.return_value = [{"text": "hello"}]
    instance.is_connected_flag = True
    return instance


@pytest.mark.asyncio
async def test_process_audio_reports_cumulative_start_offset(
    client: FunASRClient,
) -> None:
    client.audio_buffer.extend(pcm_samples(10))
    await client._process_audio()
    client.audio_buffer.extend(pcm_samples(10))
    await client._process_audio()

    assert client.on_result_callback.await_args_list[0].kwargs["start_ms"] == 0
    assert (
        client.on_result_callback.await_args_list[1].kwargs["start_ms"] == 1000
    )


@pytest.mark.asyncio
async def test_process_audio_preserves_samples_beyond_max_chunk(
    client: FunASRClient,
) -> None:
    client.max_audio_length_ms = 1000
    client.audio_buffer.extend(pcm_samples(15))

    await client._process_audio()

    assert bytes(client.audio_buffer) == pcm_samples(5)


@pytest.mark.asyncio
async def test_process_audio_extracts_sensevoice_language(
    client: FunASRClient,
) -> None:
    client.model.generate.return_value = [
        {"text": "<|zh|><|NEUTRAL|><|Speech|><|woitn|>你好"}
    ]
    client.audio_buffer.extend(pcm_samples(10))

    await client._process_audio()

    assert client.on_result_callback.await_args.kwargs["language"] == "zh"


@pytest.mark.asyncio
async def test_connect_failure_is_reported_by_extension_only() -> None:
    error_callback = AsyncMock()
    client = FunASRClient(on_error_callback=error_callback)

    with patch(
        "funasr.AutoModel",
        side_effect=RuntimeError("load failed"),
    ):
        with pytest.raises(RuntimeError, match="load failed"):
            await client.connect()

    error_callback.assert_not_awaited()
    assert not client.is_connected()


@pytest.mark.asyncio
async def test_finalize_drains_backlog_in_order(client: FunASRClient) -> None:
    client.sample_rate = 16000
    samples = np.arange(65 * client.sample_rate, dtype=np.int16)
    await client.send_audio(samples.tobytes())
    assert len(client.audio_buffer) == 35 * 16000 * 2

    await client.finalize()
    assert not client.audio_buffer
    await client.finalize()
    assert [
        (call.kwargs["start_ms"], call.kwargs["duration_ms"])
        for call in client.on_result_callback.await_args_list
    ] == [(0, 30000), (30000, 30000), (60000, 5000)]
    inputs = [c.kwargs["input"] for c in client.model.generate.call_args_list]
    np.testing.assert_array_equal(
        np.concatenate(inputs), samples.astype(np.float32) / 32768.0
    )


@pytest.mark.asyncio
async def test_finalize_keeps_incomplete_sample(client: FunASRClient) -> None:
    await client.send_audio(b"\x01\x00\x02")
    await client.finalize()
    await client.finalize()
    assert client.audio_buffer == b"\x02"
    client.model.generate.assert_called_once()

    await client.send_audio(b"\x00")
    await client.finalize()
    assert not client.audio_buffer
    np.testing.assert_array_equal(
        client.model.generate.call_args.kwargs["input"], [2 / 32768.0]
    )


@pytest.mark.asyncio
async def test_finalize_does_not_retry_failed_chunk(
    client: FunASRClient,
) -> None:
    client.on_error_callback = AsyncMock()
    client.model.generate.side_effect = [
        [{"text": "first"}],
        RuntimeError("middle chunk failed"),
        [{"text": "last"}],
    ]
    await client.send_audio(pcm_samples(650))
    await asyncio.wait_for(client.finalize(), timeout=5)

    client.on_error_callback.assert_awaited_once_with("middle chunk failed")
    assert client.model.generate.call_count == 3
    assert client.on_result_callback.await_args.kwargs["start_ms"] == 60000
    assert not client.audio_buffer


@pytest.mark.asyncio
async def test_next_write_waits_for_finalize(client: FunASRClient) -> None:
    started = asyncio.Event()
    resume = asyncio.Event()

    async def pause(**_):
        started.set()
        await resume.wait()

    client.on_result_callback.side_effect = pause
    await client.send_audio(pcm_samples(4))
    drain = asyncio.create_task(client.finalize())
    await asyncio.wait_for(started.wait(), timeout=5)
    write = asyncio.create_task(client.send_audio(pcm_samples(3)))
    try:
        await asyncio.sleep(0)
        assert not write.done()
        assert not client.audio_buffer
    finally:
        resume.set()
        await asyncio.wait_for(asyncio.gather(drain, write), timeout=5)

    assert client.audio_buffer == pcm_samples(3)
    client.model.generate.assert_called_once()


@pytest.mark.asyncio
async def test_small_frames_stay_together_until_a_pause(
    client: FunASRClient,
) -> None:
    client.sample_rate = 16000
    active = np.full(320, -2048, dtype=np.int16)
    quiet = np.full(320, 12, dtype=np.int16)
    frames = [active] * 60 + [quiet] * 15 + [active] * 60
    for frame in frames:
        await client.send_audio(frame.tobytes())
    client.model.generate.assert_not_called()

    # 600 ms of room tone closes the turn even without an explicit finalize.
    for _ in range(30):
        await client.send_audio(quiet.tobytes())
    client.model.generate.assert_called_once()
    expected = np.concatenate(frames + [quiet] * 30)
    np.testing.assert_array_equal(
        client.model.generate.call_args.kwargs["input"],
        expected.astype(np.float32) / 32768.0,
    )
    await client.finalize()
    client.on_result_callback.assert_awaited_once()
    assert client.on_result_callback.await_args.kwargs["duration_ms"] == 3300


@pytest.mark.asyncio
async def test_quiet_audio_is_not_discarded_or_split(
    client: FunASRClient,
) -> None:
    client.sample_rate = 16000
    for _ in range(100):
        await client.send_audio(pcm_samples(320))
    client.model.generate.assert_not_called()
    await client.finalize()
    client.model.generate.assert_called_once()
    assert client.on_result_callback.await_args.kwargs["duration_ms"] == 2000


@pytest.mark.asyncio
async def test_silent_window_advances_time_without_inference(
    client: FunASRClient,
) -> None:
    client.sample_rate = 16000
    await client.send_audio(bytes(32000))
    await client.finalize()
    client.model.generate.assert_not_called()
    client.on_result_callback.assert_not_awaited()

    await client.send_audio(bytes(30 * 32000) + pcm_samples(16000))
    await client.finalize()
    client.model.generate.assert_called_once()
    assert client.on_result_callback.await_args.kwargs["start_ms"] == 31000


@pytest.mark.asyncio
async def test_offsets_follow_total_samples(client: FunASRClient) -> None:
    client.sample_rate = 16000
    for count in (16016, 16031, 16031):
        await client.send_audio(pcm_samples(count))
        await client.finalize()
    assert [
        (call.kwargs["start_ms"], call.kwargs["duration_ms"])
        for call in client.on_result_callback.await_args_list
    ] == [(0, 1001), (1001, 1001), (2002, 1002)]
    assert client.processed_audio_duration_ms == 3004
    await client.disconnect()
    assert client.processed_audio_duration_ms == 0
