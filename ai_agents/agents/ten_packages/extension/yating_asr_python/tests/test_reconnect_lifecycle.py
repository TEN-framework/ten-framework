import asyncio
from unittest.mock import AsyncMock

import pytest

from .mock import make_extension


@pytest.mark.asyncio
async def test_stale_events_cannot_mutate_current_connection_state():
    extension, _ = make_extension()
    current_epoch = extension._connection_epoch
    stale_epoch = current_epoch - 1
    extension.metadata = {"session_id": "current-session"}
    extension._utterance_metadata = {"owner": "current"}
    extension._last_partial_text = "current partial"
    extension._finalize_saw_eof = False
    extension._finalize_progress.clear()

    await extension._on_vendor_event(
        {
            "pipe": {
                "asr_state": "utterance_begin",
                "asr_sentence": "stale partial",
                "asr_final": False,
                "asr_eof": True,
            }
        },
        stale_epoch,
    )
    await extension._on_vendor_event(
        {"pipe": {"asr_state": "utterance_end"}}, stale_epoch
    )
    await extension._on_vendor_event(
        {"status": "error", "detail": "stale error"}, stale_epoch
    )

    assert extension._utterance_metadata == {"owner": "current"}
    assert extension._last_partial_text == "current partial"
    assert not extension._finalize_saw_eof
    assert not extension._finalize_progress.is_set()
    extension.send_asr_result.assert_not_awaited()


@pytest.mark.asyncio
async def test_stop_cancels_reconnect_and_prevents_new_reconnect_task():
    extension, _ = make_extension()
    extension.client = None
    extension._connection_requested = True
    extension._emit_connection_transition = AsyncMock()
    extension._send_audio_actual_send_metrics = AsyncMock()

    extension._schedule_reconnect()
    reconnect_task = extension._reconnect_task
    assert reconnect_task is not None

    await extension.on_stop(extension.ten_env)

    assert extension.stopped
    assert reconnect_task.done()
    assert extension._reconnect_task is None
    extension._schedule_reconnect(immediate=True)
    assert extension._reconnect_task is None

    await asyncio.gather(reconnect_task, return_exceptions=True)
