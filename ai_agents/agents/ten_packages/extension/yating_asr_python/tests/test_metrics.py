import asyncio
import json
from unittest.mock import AsyncMock, patch

import pytest

from .mock import FakeYatingClient, audio_frame, make_extension


class _MetricsClient(FakeYatingClient):
    connections = 0

    def __init__(self, _config):
        super().__init__()
        type(self).connections += 1
        self.token_latency_ms = type(self).connections * 10
        self.ready_latency_ms = type(self).connections * 20

    async def connect(self):
        return None

    async def receive_event(self):
        await asyncio.Future()


@pytest.mark.asyncio
async def test_ttfw_starts_only_after_first_chunk_reaches_transport():
    extension, client = make_extension()

    for _ in range(6):
        await extension._consume_audio_frame(
            extension.ten_env,
            audio_frame(bytes(320), session_id="session"),
        )
        assert extension.first_audio_time is None
        assert not client.sent

    await extension._consume_audio_frame(
        extension.ten_env,
        audio_frame(bytes(320), session_id="session"),
    )

    assert extension.first_audio_time is not None
    assert [len(chunk) for chunk in client.sent] == [2000]
    assert len(extension._pending_audio) == 240


@pytest.mark.asyncio
async def test_audio_timeline_counts_only_successfully_sent_pcm_chunks():
    extension, client = make_extension()
    payload = bytes(3200)
    assert await extension.send_audio(audio_frame(payload), "session")

    assert [len(chunk) for chunk in client.sent] == [2000]
    assert len(extension._pending_audio) == 1200
    assert extension.audio_timeline.total_user_audio_duration == 62

    async with extension._io_lock:
        await extension._flush_pending_locked(include_remainder=True)
    assert [len(chunk) for chunk in client.sent] == [2000, 1200]
    assert extension.audio_timeline.total_user_audio_duration == 100


@pytest.mark.asyncio
async def test_vendor_metrics_wait_for_and_follow_each_connection_session():
    extension, _ = make_extension()
    extension.client = None
    extension._emit_connection_transition = AsyncMock()
    extension.ten_env.send_data = AsyncMock()
    del extension.send_vendor_metrics
    _MetricsClient.connections = 0

    with patch("yating_asr_python.extension.YatingASRClient", _MetricsClient):
        await extension.start_connection()
        extension.ten_env.send_data.assert_not_awaited()
        await extension._consume_audio_frame(
            extension.ten_env,
            audio_frame(bytes(320), session_id="session-1"),
        )

        await extension.stop_connection()
        extension.metadata = {"session_id": "session-1"}
        extension.session_id = "session-1"
        await extension.start_connection()
        assert extension.ten_env.send_data.await_count == 1
        await extension._consume_audio_frame(
            extension.ten_env,
            audio_frame(bytes(320)),
        )
        assert extension.ten_env.send_data.await_count == 1
        await extension._consume_audio_frame(
            extension.ten_env,
            audio_frame(bytes(320), session_id="session-2"),
        )

    payloads = []
    for call in extension.ten_env.send_data.await_args_list:
        data = call.args[0]
        assert data.get_name() == "metrics"
        raw, error = data.get_property_to_json(None)
        assert error is None
        payloads.append(json.loads(raw))

    assert [payload["metadata"]["session_id"] for payload in payloads] == [
        "session-1",
        "session-2",
    ]
    assert [payload["metrics"]["vendor_metrics"] for payload in payloads] == [
        {"token_latency_ms": 10, "ready_latency_ms": 20},
        {"token_latency_ms": 20, "ready_latency_ms": 40},
    ]

    await extension.stop_connection()


def test_vendor_metadata_contains_no_api_key_or_one_time_token():
    extension, _ = make_extension()
    metadata = extension.vendor_metadata()
    assert metadata["pipeline"] == "asr-zh-tw-std"
    assert metadata["language"] == "zh-TW"
    assert "api_key" not in metadata
    assert "token" not in metadata["url"]
