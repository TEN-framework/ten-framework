import asyncio
from unittest.mock import MagicMock

import pytest

from .mock import make_extension


@pytest.mark.asyncio
async def test_finalize_flushes_remainder_waits_for_final_and_eof_then_closes():
    extension, client = make_extension()
    extension.finalize_id = "finalize-1"
    extension._finalize_context = {"session_id": "session-1"}
    extension._pending_audio.extend(b"\x01\x02" * 160)
    extension._pending_session_id = "session-1"

    task = asyncio.create_task(extension.finalize("session-1"))
    while b"" not in client.sent:
        await asyncio.sleep(0)
    await extension._on_vendor_event(
        {
            "pipe": {
                "asr_sentence": "done",
                "asr_final": True,
                "asr_begin_time": 0,
                "asr_end_time": 0.01,
                "asr_eof": True,
            }
        },
        extension._connection_epoch,
    )
    await task

    assert client.sent == [b"\x01\x02" * 160, b""]
    assert client.closed
    extension.send_asr_result.assert_awaited_once()
    extension.send_asr_finalize_end.assert_awaited_once()
    extension.send_asr_error.assert_not_awaited()


@pytest.mark.asyncio
async def test_finalize_does_not_consume_next_turn_token_eagerly():
    extension, client = make_extension()
    extension.auto_connect = True
    extension._connection_requested = True
    extension._schedule_reconnect = MagicMock()
    extension._pending_audio.extend(bytes(320))
    extension._pending_session_id = "session-1"

    task = asyncio.create_task(extension.finalize("session-1"))
    while b"" not in client.sent:
        await asyncio.sleep(0)
    await extension._on_vendor_event(
        {
            "pipe": {
                "asr_sentence": "done",
                "asr_final": True,
                "asr_begin_time": 0,
                "asr_end_time": 0.01,
                "asr_eof": True,
            }
        },
        extension._connection_epoch,
    )
    await task

    extension._schedule_reconnect.assert_not_called()


@pytest.mark.asyncio
async def test_finalize_without_vendor_ack_is_bounded_and_never_fabricates_result():
    extension, client = make_extension()
    extension.config.finalize_timeout_ms = 1
    extension._pending_audio.extend(bytes(320))
    await extension.finalize(None)
    assert b"" in client.sent
    extension.send_asr_result.assert_not_awaited()
    extension.send_asr_error.assert_awaited_once()
    extension.send_asr_finalize_end.assert_awaited_once()


@pytest.mark.asyncio
async def test_finalize_requires_final_after_nonempty_partial_even_with_eof():
    extension, client = make_extension()
    extension.config.finalize_timeout_ms = 1
    extension._pending_audio.extend(bytes(320))

    task = asyncio.create_task(extension.finalize(None))
    while b"" not in client.sent:
        await asyncio.sleep(0)
    await extension._on_vendor_event(
        {
            "pipe": {
                "asr_sentence": "partial",
                "asr_final": False,
                "asr_begin_time": 0,
                "asr_end_time": 0.01,
                "asr_eof": True,
            }
        },
        extension._connection_epoch,
    )
    await task

    extension.send_asr_result.assert_awaited_once()
    reported = extension.send_asr_error.await_args.args[0]
    assert reported.vendor_info.code == "finalize_timeout"
    extension.send_asr_finalize_end.assert_awaited_once()


@pytest.mark.asyncio
async def test_shutdown_cancellation_emits_no_finalize_end():
    extension, client = make_extension()
    extension._pending_audio.extend(bytes(320))
    task = asyncio.create_task(extension.finalize(None))
    while b"" not in client.sent:
        await asyncio.sleep(0)

    extension.stopped = True
    task.cancel()
    await task

    extension.send_asr_finalize_end.assert_not_awaited()


@pytest.mark.asyncio
async def test_normal_close_without_final_or_eof_reports_incomplete_finalize():
    extension, client = make_extension()
    extension._pending_audio.extend(bytes(320))
    epoch = extension._connection_epoch
    task = asyncio.create_task(extension.finalize(None))
    while b"" not in client.sent:
        await asyncio.sleep(0)

    await extension._lose_connection(None, epoch)
    await task

    reported = extension.send_asr_error.await_args.args[0]
    assert reported.vendor_info.code == "finalize_incomplete"
    extension.send_asr_finalize_end.assert_awaited_once()
