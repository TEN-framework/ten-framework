#
# This file is part of TEN Framework, an open source project.
# Licensed under the Apache License, Version 2.0.
#

import asyncio
import json
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from ten_ai_base.asr import AsyncASRBaseExtension
from ten_ai_base.message import ModuleErrorCode
from ten_ai_base.const import DATA_IN_ASR_FINALIZE
from ten_runtime import AudioFrame, Data

from funasr_asr_python.config import FunASRConfig
from funasr_asr_python.extension import FunASRExtension
from funasr_asr_python.funasr_client import FunASRClient


@pytest.fixture
def extension() -> FunASRExtension:
    instance = FunASRExtension("test_funasr")
    instance.ten_env = MagicMock()
    instance.ten_env.log_debug = MagicMock()
    instance.ten_env.log_error = MagicMock()
    instance.ten_env.log_info = MagicMock()
    instance.ten_env.log_warn = MagicMock()
    instance.ten_env.send_data = AsyncMock()
    instance.send_connect_delay_metrics = AsyncMock()
    instance.on_disconnected = AsyncMock()
    return instance


@pytest.mark.asyncio
async def test_start_connection_reports_connected(
    extension: FunASRExtension,
) -> None:
    extension.config = FunASRConfig(params={})
    extension.on_connected = AsyncMock()
    extension.audio_timeline = MagicMock()
    extension.audio_timeline.get_total_user_audio_duration.return_value = 0

    with patch("funasr_asr_python.extension.FunASRClient") as client_class:
        client = client_class.return_value
        client.connect = AsyncMock()
        client.is_connected.return_value = False

        await extension.start_connection()

    extension.on_connected.assert_awaited_once_with()
    extension.send_connect_delay_metrics.assert_awaited_once()


@pytest.mark.asyncio
async def test_start_connection_failure_reports_disconnected(
    extension: FunASRExtension,
) -> None:
    extension.config = FunASRConfig(params={})
    extension.send_asr_error = AsyncMock()
    extension.on_disconnected = AsyncMock()

    with patch("funasr_asr_python.extension.FunASRClient") as client_class:
        client = client_class.return_value
        client.connect = AsyncMock(side_effect=RuntimeError("load failed"))
        client.is_connected.return_value = False

        await extension.start_connection()

    assert extension.send_asr_error.await_count == 1
    extension.on_disconnected.assert_awaited_once()
    assert extension.client is None


@pytest.mark.asyncio
async def test_stop_connection_reports_disconnected(
    extension: FunASRExtension,
) -> None:
    client = MagicMock()
    client.disconnect = AsyncMock()
    extension.client = client
    extension.on_disconnected = AsyncMock()

    await extension.stop_connection()

    extension.on_disconnected.assert_awaited_once_with(
        code=0, message="stopped"
    )


@pytest.mark.asyncio
async def test_finalize_always_reports_completion(
    extension: FunASRExtension,
) -> None:
    extension.config = FunASRConfig(finalize_mode="disconnect")
    client = MagicMock()
    client.finalize = AsyncMock()
    extension.client = client
    extension.send_asr_finalize_end = AsyncMock()

    await extension.finalize(None)

    client.finalize.assert_awaited_once_with()
    extension.send_asr_finalize_end.assert_awaited_once_with()


@pytest.mark.asyncio
async def test_send_audio_does_not_mask_lock_failure(
    extension: FunASRExtension,
) -> None:
    client = MagicMock()
    client.is_connected.return_value = True
    extension.client = client
    frame = MagicMock()
    frame.lock_buf.side_effect = RuntimeError("lock failed")

    result = await extension.send_audio(frame, None)

    assert result is False
    frame.unlock_buf.assert_not_called()


@pytest.mark.asyncio
async def test_result_uses_detected_language_when_config_is_auto(
    extension: FunASRExtension,
) -> None:
    extension.config = FunASRConfig(params={"language": "auto"})
    extension.audio_timeline = MagicMock()
    extension.audio_timeline.get_audio_duration_before_time.return_value = 0
    extension.send_asr_result = AsyncMock()

    await extension._on_result(
        text="你好",
        start_ms=0,
        duration_ms=1000,
        language="zh",
        final=False,
    )

    result = extension.send_asr_result.await_args.args[0]
    assert result.language == "zh-CN"


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["silence", "disconnect"])
async def test_finalize_end_follows_all_results(
    extension: FunASRExtension, mode: str
) -> None:
    extension.config = FunASRConfig(finalize_mode=mode)
    extension.audio_timeline = MagicMock()
    extension.audio_timeline.get_audio_duration_before_time.side_effect = int
    events = []
    extension.send_asr_result = AsyncMock(
        side_effect=lambda result: events.append(result.start_ms)
    )
    extension.send_asr_finalize_end = AsyncMock(
        side_effect=lambda: events.append("end")
    )
    client = FunASRClient(
        sample_rate=10, on_result_callback=extension._on_result
    )
    extension.client = client
    client.model = MagicMock()
    client.model.generate.return_value = [{"text": "hello"}]
    client.is_connected_flag = True

    await client.send_audio(b"\x01\x00" * 650)
    await extension.finalize(None)
    assert events == [0, 30000, 60000, "end"]


@pytest.mark.asyncio
async def test_finalize_end_on_client_error(extension: FunASRExtension) -> None:
    extension.config = FunASRConfig()
    extension.client = MagicMock()
    extension.client.finalize = AsyncMock(side_effect=RuntimeError("failed"))
    extension.send_asr_finalize_end = AsyncMock()

    with pytest.raises(RuntimeError, match="failed"):
        await extension.finalize(None)

    extension.send_asr_finalize_end.assert_awaited_once_with()


async def init_extension(extension, config="{}"):
    extension.ten_env.get_property_to_json = AsyncMock(
        return_value=(config, None)
    )
    extension.send_asr_error = AsyncMock()
    with patch.object(AsyncASRBaseExtension, "on_init", new_callable=AsyncMock):
        await extension.on_init(extension.ten_env)


@pytest.mark.asyncio
@pytest.mark.parametrize("samples", [480000, 8000], ids=["send", "finalize"])
async def test_inference_error_does_not_block_next_turn(
    extension: FunASRExtension, samples: int
) -> None:
    await init_extension(extension)
    extension.send_asr_finalize_end = AsyncMock()
    extension.send_asr_result = AsyncMock()
    extension.audio_timeline = MagicMock()
    extension.audio_timeline.get_audio_duration_before_time.side_effect = int
    client = FunASRClient(
        on_result_callback=extension._on_result,
        on_error_callback=extension._on_error,
    )
    extension.client = client
    client.model = MagicMock()
    client.model.generate.side_effect = [
        RuntimeError("inference failed"),
        [{"text": "next turn"}],
    ]
    client.is_connected_flag = True

    async def turn(size):
        frame = MagicMock()
        frame.lock_buf.return_value = b"\x01\x00" * size
        assert await extension.send_audio(frame, "s1")
        frame.unlock_buf.assert_called_once_with(frame.lock_buf.return_value)
        await extension.finalize("s1")

    await asyncio.wait_for(turn(samples), timeout=2)
    extension.send_asr_error.assert_awaited_once()
    error, vendor = extension.send_asr_error.await_args.args
    assert error.code == int(ModuleErrorCode.NON_FATAL_ERROR.value)
    assert vendor.code == "inference_failed"
    assert extension.client is client and client.is_connected()
    await asyncio.wait_for(turn(8000), timeout=2)
    assert extension.send_asr_finalize_end.await_count == 2
    extension.send_asr_result.assert_awaited_once()
    result = extension.send_asr_result.await_args.args[0]
    assert result.text == "next turn"
    assert result.start_ms == samples // 16


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "config",
    [
        '{"params":{"sample_rate":8000}}',
        '{"params":{"token":"secret-value","use_itn":"no"}}',
        '{"finalize_mode":"invalid"}',
        '{"params":"secret-value"}',
    ],
)
async def test_invalid_config_never_starts_default_model(
    extension: FunASRExtension, config: str
) -> None:
    with patch("funasr_asr_python.extension.FunASRClient") as factory:
        factory.return_value.connect = AsyncMock()
        extension.on_connected = AsyncMock()
        await init_extension(extension, config)
        await extension.start_connection()
        factory.assert_not_called()
    extension.send_asr_error.assert_awaited_once()
    error = extension.send_asr_error.await_args.args[0]
    assert error.code == int(ModuleErrorCode.FATAL_ERROR.value)
    assert "secret-value" not in error.message
    assert "secret-value" not in str(extension.ten_env.log_error.call_args_list)


@pytest.mark.asyncio
async def test_audio_timeline_counts_only_complete_samples(
    extension: FunASRExtension,
) -> None:
    extension.config = FunASRConfig()
    extension.audio_timeline = MagicMock()
    extension.client = MagicMock()
    extension.client.send_audio = AsyncMock()
    total = 0

    async def accept(data):
        nonlocal total
        total += len(data)
        updates = extension.audio_timeline.add_user_audio.call_args_list
        assert sum(call.args[0] for call in updates) == total // 32

    extension.client.send_audio.side_effect = accept
    for size in (31, 1, 640, 15, 1, 16):
        frame = MagicMock()
        frame.lock_buf.return_value = bytes(size)
        assert await extension.send_audio(frame, "s1")
    assert total == 22 * 32


@pytest.mark.asyncio
async def test_concurrent_finalizes_keep_ids_and_session_metadata(
    extension: FunASRExtension,
) -> None:
    extension.config = FunASRConfig()
    extension.metadata = {"session_id": "old"}
    completed = []

    async def base_data(env, data):
        extension.finalize_id = data.get_property_string("finalize_id")[0]
        await asyncio.sleep(0)
        await extension.finalize(None)

    async def record():
        completed.append(
            (extension.finalize_id, extension.metadata["session_id"])
        )

    def request(name):
        data = MagicMock()
        data.get_name.return_value = DATA_IN_ASR_FINALIZE
        data.get_property_string.return_value = (name, None)
        data.get_property_to_json.return_value = (
            '{"session_id": "' + name + '"}',
            None,
        )
        return extension.on_data(extension.ten_env, data)

    extension.send_asr_finalize_end = record
    with patch.object(AsyncASRBaseExtension, "on_data", side_effect=base_data):
        await asyncio.wait_for(
            asyncio.gather(request("a"), request("b")), timeout=2
        )

    assert completed == [("a", "a"), ("b", "b")]
    assert extension.metadata == {"session_id": "old"}


@pytest.mark.asyncio
async def test_finalize_waits_for_queued_audio_across_turns(
    extension: FunASRExtension,
) -> None:
    extension.config = FunASRConfig()
    client = FunASRClient(on_result_callback=extension._on_result)
    client.model = MagicMock()
    client.model.generate.return_value = [{"text": "<|en|>hello"}]
    client.is_connected_flag = True
    extension.client = client
    events = []

    async def capture(data):
        if data.get_name() in ("asr_finalize_end", "asr_result"):
            events.append(json.loads(data.get_property_to_json(None)[0]))

    env = extension.ten_env
    env.send_data.side_effect = capture
    consumer = asyncio.create_task(extension._audio_frame_consumer())
    try:
        for index, session in enumerate(("s0", "s0", "s1")):
            frame = AudioFrame.create("pcm")
            frame.alloc_buf(16000)
            buf = frame.lock_buf()
            try:
                buf[:] = b"\x01\x00" * 8000
            finally:
                frame.unlock_buf(buf)
            metadata = {"session_id": session}
            frame.set_property_from_json("metadata", json.dumps(metadata))
            request = Data.create(DATA_IN_ASR_FINALIZE)
            end = {"finalize_id": str(index), "metadata": metadata}
            request.set_property_from_json(None, json.dumps(end))

            await extension.on_audio_frame(env, frame)
            await asyncio.wait_for(extension.on_data(env, request), timeout=2)
            assert len(events) == 2 * (index + 1)
            assert events[-2]["start_ms"] == 500 * index
            assert events[-2]["metadata"] == metadata
            assert events[-1] == end
    finally:
        consumer.cancel()
        await asyncio.gather(consumer, return_exceptions=True)
