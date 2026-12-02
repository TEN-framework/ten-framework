import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from .mock import FakeYatingClient, audio_frame, make_extension


@pytest.mark.asyncio
async def test_single_reconnect_owner_and_immediate_finalize_replacement():
    extension, _ = make_extension()
    extension.client = None
    extension._connection_requested = True
    replacement = FakeYatingClient()

    async def connect_once():
        extension.client = replacement

    extension._ensure_connection = AsyncMock(side_effect=connect_once)
    extension._schedule_reconnect(immediate=True)
    first_task = extension._reconnect_task
    extension._schedule_reconnect(immediate=True)
    assert extension._reconnect_task is first_task
    await first_task
    extension._ensure_connection.assert_awaited_once()
    assert extension.client is replacement


@pytest.mark.asyncio
async def test_transient_disconnect_reports_once_and_schedules_reconnect():
    extension, client = make_extension()
    extension._connection_requested = True
    extension._schedule_reconnect = MagicMock()
    from yating_asr_python.client import YatingClientError

    await extension._lose_connection(
        YatingClientError("network", "closed", retryable=True),
        extension._connection_epoch,
    )
    assert client.closed
    extension.send_asr_error.assert_awaited_once()
    extension.on_disconnected.assert_awaited_once()
    extension._schedule_reconnect.assert_called_once()


@pytest.mark.asyncio
async def test_disconnected_buffer_never_merges_two_sessions():
    extension, _ = make_extension()
    extension.client = None
    first = audio_frame(session_id="session-1")
    second = audio_frame(session_id="session-2")

    await extension._consume_audio_frame(extension.ten_env, first)
    await extension._consume_audio_frame(extension.ten_env, second)

    assert extension.buffered_frames.qsize() == 1
    assert extension.buffered_frames.get_nowait() is second
    assert extension._buffered_session == "session-2"
    assert extension.audio_timeline.total_dropped_audio_duration == 10


@pytest.mark.asyncio
async def test_partial_chunk_is_discarded_before_replaying_another_session():
    extension, old_client = make_extension()

    assert not await extension.send_audio(audio_frame(b"A" * 320), "session-1")
    assert bytes(extension._pending_audio) == b"A" * 320
    assert extension._pending_session_id == "session-1"

    old_client.is_ready = False
    extension.client = None
    for _ in range(7):
        await extension._consume_audio_frame(
            extension.ten_env,
            audio_frame(b"B" * 320, session_id="session-2"),
        )

    assert not extension._pending_audio
    assert extension._pending_session_id is None
    assert extension.audio_timeline.total_dropped_audio_duration == 10

    replacement = FakeYatingClient()
    extension.client = replacement
    extension._requeue_buffered_frames()
    while not extension.audio_frames_queue.empty():
        await extension._consume_audio_frame(
            extension.ten_env,
            extension.audio_frames_queue.get_nowait(),
        )

    assert replacement.sent == [b"B" * 2000]
    assert bytes(extension._pending_audio) == b"B" * 240
    assert extension._pending_session_id == "session-2"


@pytest.mark.asyncio
async def test_failed_send_pcm_is_discarded_at_next_session_boundary():
    from yating_asr_python.client import YatingClientError

    class FailingClient(FakeYatingClient):
        async def send_bytes(self, _payload):
            raise YatingClientError(
                "network",
                "send failed",
                retryable=True,
            )

    extension, _ = make_extension()
    extension.client = FailingClient()
    extension._schedule_reconnect = MagicMock()

    assert not await extension.send_audio(audio_frame(b"A" * 2000), "session-1")
    assert bytes(extension._pending_audio) == b"A" * 2000
    assert extension._pending_session_id == "session-1"
    assert extension.client is None

    await extension._consume_audio_frame(
        extension.ten_env,
        audio_frame(b"B" * 320, session_id="session-2"),
    )

    assert not extension._pending_audio
    assert extension._pending_session_id is None
    assert extension._buffered_session == "session-2"
    assert extension.audio_timeline.total_dropped_audio_duration == 62


@pytest.mark.asyncio
async def test_default_retry_recovers_after_more_than_two_transient_failures():
    from yating_asr_python.client import YatingClientError

    class FlakyConnectableClient(FakeYatingClient):
        attempts = 0

        def __init__(self, _config):
            super().__init__()

        async def connect(self):
            type(self).attempts += 1
            if type(self).attempts <= 3:
                raise YatingClientError(
                    "503",
                    "temporarily unavailable",
                    retryable=True,
                )

        async def receive_event(self):
            await asyncio.Future()

    extension, _ = make_extension()
    extension.client = None
    extension._connection_requested = True
    extension._emit_connection_transition = AsyncMock()
    assert extension.config.max_reconnect_attempts == 0

    with patch(
        "yating_asr_python.extension.YatingASRClient",
        FlakyConnectableClient,
    ):
        extension._schedule_reconnect(immediate=True)
        await extension._reconnect_task

    assert FlakyConnectableClient.attempts == 4
    assert extension.is_connected()
    assert extension._reconnect_attempt == 0
    assert extension._permanent_error is None
    assert extension.send_asr_error.await_count == 3
    assert all(
        call.args[0].code == 1000
        for call in extension.send_asr_error.await_args_list
    )
    await extension.stop_connection()


@pytest.mark.asyncio
async def test_reconnect_limit_prevents_unbounded_token_attempts():
    extension, _ = make_extension()
    extension.client = None
    extension.config.max_reconnect_attempts = 2
    extension._ensure_connection = AsyncMock()

    extension._schedule_reconnect(immediate=True)
    await extension._reconnect_task

    assert extension._ensure_connection.await_count == 2
    assert extension._permanent_error is not None
    assert extension._permanent_error.code == "retry_exhausted"
    reported = extension.send_asr_error.await_args.args[0]
    assert reported.vendor_info.code == "retry_exhausted"


def test_ready_replay_places_disconnected_audio_before_live_queue():
    extension, _ = make_extension()
    buffered = audio_frame(session_id="session-1")
    live = audio_frame(session_id="session-1")
    extension.buffered_frames.put_nowait(buffered)
    extension.buffered_frames_size = len(buffered.get_buf())
    extension._buffered_session = "session-1"
    extension.audio_frames_queue.put_nowait(live)

    extension._requeue_buffered_frames()

    assert extension.session_id == "session-1"
    assert extension.audio_frames_queue.get_nowait() is buffered
    assert extension.audio_frames_queue.get_nowait() is live


def test_connection_is_not_exposed_while_ready_state_is_being_swapped():
    extension, _ = make_extension()
    assert extension.is_connected()
    extension._connection_swapping = True
    assert not extension.is_connected()


def test_ready_replay_drops_earlier_session_before_socket_is_exposed():
    extension, _ = make_extension()
    buffered = audio_frame(session_id="session-1")
    next_session = audio_frame(session_id="session-2")
    extension.buffered_frames.put_nowait(buffered)
    extension.buffered_frames_size = len(buffered.get_buf())
    extension._buffered_session = "session-1"
    extension.audio_frames_queue.put_nowait(next_session)

    extension._requeue_buffered_frames()

    assert extension.audio_frames_queue.qsize() == 1
    assert extension.audio_frames_queue.get_nowait() is next_session
    assert extension.audio_timeline.total_dropped_audio_duration == 10


@pytest.mark.asyncio
async def test_start_connection_exposes_ready_only_after_replay_is_ordered():
    class ConnectableClient(FakeYatingClient):
        def __init__(self, _config):
            super().__init__()

        async def connect(self):
            return None

        async def receive_event(self):
            await asyncio.Future()

    extension, _ = make_extension()
    extension.client = None
    extension._emit_connection_transition = AsyncMock()
    buffered = audio_frame(session_id="session-1")
    live = audio_frame(session_id="session-1")
    extension.buffered_frames.put_nowait(buffered)
    extension.buffered_frames_size = len(buffered.get_buf())
    extension._buffered_session = "session-1"
    extension.audio_frames_queue.put_nowait(live)

    with patch(
        "yating_asr_python.extension.YatingASRClient",
        ConnectableClient,
    ):
        await extension.start_connection()

    assert extension.is_connected()
    extension.on_connected.assert_awaited_once()
    assert extension.audio_frames_queue.get_nowait() is buffered
    assert extension.audio_frames_queue.get_nowait() is live
    await extension.stop_connection()
