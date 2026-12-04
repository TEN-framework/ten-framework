"""The extension continues a dropped Router stream end to end: real
SpekoASRClient, real TEN reporting, and the fake relay of test_continuation."""

import asyncio
import json
import struct
from unittest.mock import AsyncMock, MagicMock

import pytest
from ten_ai_base.message import ModuleErrorCode
from ten_runtime import Data

from speko_asr_python.config import SpekoASRConfig
from speko_asr_python.extension import SpekoASRExtension
import test_continuation
from test_continuation import BLOCK, BLOCK_MS, FakeRelay, block, relay

VALUES = list(range(1, 41))  # 4 s, 40 distinct words


def extension(origin, **params):
    # These cases test continuation itself: on from the first byte, not only
    # once covered_ms has made the stream exact ("auto").
    params.setdefault("continuation", True)
    ext = SpekoASRExtension("speko")
    ext.config = SpekoASRConfig(
        api_key="test-secret-key-long", base_url=origin, **params
    )
    ext.ten_env = MagicMock()
    events = []

    async def send(data):
        raw, _ = data.get_property_to_json("")
        events.append((data.get_name(), json.loads(raw)))

    ext.ten_env.send_data = AsyncMock(side_effect=send)
    return ext, events


def frame(audio):
    item = MagicMock()
    item.get_buf.return_value = audio
    item.lock_buf.return_value = audio
    item.get_property_to_json.return_value = (
        json.dumps({"session_id": "s"}),
        None,
    )
    return item


def finalize_data(finalize_id):
    data = Data.create("asr_finalize")
    data.set_property_string("finalize_id", finalize_id)
    data.set_property_from_json("metadata", json.dumps({"session_id": "s"}))
    return data


def payloads(events, name):
    return [payload for kind, payload in events if kind == name]


async def stream(ext, values):
    for value in values:
        assert await ext.send_audio(frame(block(value)), "s")
        await asyncio.sleep(0.005)
    await ext.on_data(ext.ten_env, finalize_data("end"))


def final_words(events):
    return [
        word
        for result in payloads(events, "asr_result")
        if result["final"]
        for word in result["text"].split()
    ]


@pytest.mark.asyncio
async def test_a_dropped_stream_continues_without_losing_or_repeating_words():
    fake = FakeRelay(
        drop=lambda conn, event, info: conn == 0
        and event == "bytes"
        and info == 15 * BLOCK
    )
    async with relay(fake) as origin:
        ext, events = extension(origin)
        await ext.start_connection()
        await stream(ext, VALUES)
        await ext.stop_connection()
    first, second = (json.loads(dial.configure) for dial in fake.dials[:2])
    assert first["continuation"] == {}
    # Continues the first session from where its audio was finalized.
    assert second["continuation"]["of"] == "req_0"
    assert second["continuation"]["audio_offset_ms"] == 12 * BLOCK_MS
    assert final_words(events) == [f"w{value}" for value in VALUES]
    # Each word sits at its own block's place on TEN's audio timeline.
    starts = [
        (word["word"], word["start_ms"])
        for result in payloads(events, "asr_result")
        if result["final"]
        for word in result["words"]
    ]
    assert starts == [
        (f"w{value}", index * BLOCK_MS) for index, value in enumerate(VALUES)
    ]
    # The stream never stopped for TEN: no error, no disconnect.
    assert not payloads(events, "error")
    assert [
        status["current"]
        for status in payloads(events, "connection_status_changed")
    ] == ["connecting", "connected"]
    assert len(payloads(events, "asr_finalize_end")) == 1


@pytest.mark.asyncio
async def test_an_unsure_seam_is_one_non_fatal_error_and_the_stream_goes_on():
    # Untimed finals, no covered_ms, and every word the same: the overlap
    # cannot be matched, so the seam is reported instead of guessed.
    fake = FakeRelay(
        covered=False,
        timed=False,
        drop=lambda conn, event, info: conn == 0
        and event == "bytes"
        and info == 23 * BLOCK,
    )
    async with relay(fake) as origin:
        ext, events = extension(origin)
        await ext.start_connection()
        await stream(ext, [7] * 40)
        await ext.stop_connection()
    errors = payloads(events, "error")
    assert errors and all(
        error["code"] == int(ModuleErrorCode.NON_FATAL_ERROR.value)
        and error["vendor_info"]["code"] == "session_gap"
        for error in errors
    )
    assert ext._permanent_error is None
    assert len(payloads(events, "asr_finalize_end")) == 1


@pytest.mark.asyncio
async def test_continuation_off_starts_a_plain_session_as_before():
    fake = FakeRelay(
        drop=lambda conn, event, info: conn == 0
        and event == "bytes"
        and info == 15 * BLOCK
    )
    async with relay(fake) as origin:
        ext, events = extension(origin, continuation=False)
        await ext.start_connection()
        for value in VALUES[:16]:
            await ext.send_audio(frame(block(value)), "s")
            await asyncio.sleep(0.005)
        for _ in range(100):
            if len(fake.dials) >= 2:
                break
            await asyncio.sleep(0.05)
        await ext.stop_connection()
    assert all(
        "continuation" not in json.loads(dial.configure) for dial in fake.dials
    )
    # The drop is reported and recovered the old way: a new session.
    assert len(fake.dials) == 2
    assert "disconnected" in [
        status["current"]
        for status in payloads(events, "connection_status_changed")
    ]


async def wait_until(predicate, seconds=10.0):
    for _ in range(int(seconds / 0.02)):
        if predicate():
            return
        await asyncio.sleep(0.02)
    raise AssertionError("condition not reached")


def drop_at_15(conn, event, info):
    return conn == 0 and event == "bytes" and info == 15 * BLOCK


@pytest.mark.asyncio
async def test_redials_share_the_reconnect_ceiling_and_backoff():
    dial_times = []

    def refuse(index):
        dial_times.append(asyncio.get_running_loop().time())
        if index == 0:
            return None
        return {"code": "provider_unavailable", "retryable": True}

    fake = FakeRelay(drop=drop_at_15, refuse=refuse)
    async with relay(fake) as origin:
        ext, events = extension(origin, max_reconnect_attempts=2)
        ext.RECONNECT_DELAYS = (0.1, 0.3)
        await ext.start_connection()
        for value in VALUES[:20]:
            await ext.send_audio(frame(block(value)), "s")
            await asyncio.sleep(0.005)
        await wait_until(lambda: ext._permanent_error is not None)
        await asyncio.sleep(0.3)
        await ext.stop_connection()
    # The first session, then exactly the ceiling's two redials.
    assert len(fake.dials) == 3
    # The backoff schedule, not a fixed retry delay: 0.3 s before the second.
    assert dial_times[2] - dial_times[1] >= 0.3
    # ... and only that: the session's own retry delay does not add to it.
    assert dial_times[2] - dial_times[1] < 0.3 + 0.2
    fatal = [
        error
        for error in payloads(events, "error")
        if error["code"] == int(ModuleErrorCode.FATAL_ERROR.value)
    ]
    assert [error["vendor_info"]["code"] for error in fatal] == [
        "retry_exhausted"
    ]


class AbortingResponse(test_continuation._WebSocketResponse):
    """Drops the TCP connection without a close frame."""

    async def close(self):
        self._connection.transport.abort()


@pytest.mark.asyncio
async def test_an_abnormal_drop_that_recovers_is_one_non_fatal_error(
    monkeypatch,
):
    monkeypatch.setattr(
        test_continuation.web, "WebSocketResponse", AbortingResponse
    )
    fake = FakeRelay(drop=drop_at_15)
    async with relay(fake) as origin:
        ext, events = extension(origin)
        await ext.start_connection()
        await stream(ext, VALUES)
        await ext.stop_connection()
    assert final_words(events) == [f"w{value}" for value in VALUES]
    errors = payloads(events, "error")
    assert [
        (error["code"], error["vendor_info"]["code"]) for error in errors
    ] == [(int(ModuleErrorCode.NON_FATAL_ERROR.value), "socket_closed")]
    assert "disconnected" not in [
        status["current"]
        for status in payloads(events, "connection_status_changed")
    ]


@pytest.mark.asyncio
async def test_a_refused_continuation_leaves_the_fresh_session_to_decide():
    fake = FakeRelay(
        drop=drop_at_15,
        refuse=lambda index: (
            {"code": "route_not_found", "retryable": False}
            if index == 1
            else None
        ),
    )
    async with relay(fake) as origin:
        ext, events = extension(origin)
        ext.RECONNECT_DELAYS = (0.05,)
        await ext.start_connection()
        for value in VALUES[:20]:
            await ext.send_audio(frame(block(value)), "s")
            await asyncio.sleep(0.005)
        await wait_until(lambda: len(fake.dials) >= 3 and ext.is_connected())
        await ext.stop_connection()
    assert ext._permanent_error is None
    errors = payloads(events, "error")
    # Non-fatal: the refusal, then the audio the refused stream never got
    # finalized, as a gap.
    assert [
        (error["code"], error["vendor_info"]["code"]) for error in errors
    ] == [
        (int(ModuleErrorCode.NON_FATAL_ERROR.value), "route_not_found"),
        (int(ModuleErrorCode.NON_FATAL_ERROR.value), "session_gap"),
    ]
    # A fresh session, not another continuation.
    assert json.loads(fake.dials[2].configure)["continuation"] == {}


@pytest.mark.asyncio
async def test_router_fields_are_sanitized_before_logging():
    ext, events = extension("https://router.speko.dev")
    ext.client = MagicMock(is_ready=True)
    await ext._on_router_event(
        {"type": "session.reconnecting", "cause": "bad\nSECRET-MARK"}
    )
    await ext._on_router_event(
        {
            "type": "session.continued",
            "request_id": "req SECRET-MARK",
            "route": {"provider": "p\nSECRET-MARK", "model": "m"},
            "replayed_ms": 0,
        }
    )
    logged = [
        str(call.args[0])
        for method in (
            ext.ten_env.log_info,
            ext.ten_env.log_warn,
            ext.ten_env.log_error,
        )
        for call in method.call_args_list
    ]
    assert logged and not any("SECRET-MARK" in line for line in logged)
    (error,) = payloads(events, "error")
    assert "SECRET-MARK" not in json.dumps(error)
    assert error["vendor_info"]["code"] == "invalid"


@pytest.mark.asyncio
async def test_an_account_refusal_met_by_a_continuation_is_fatal():
    fake = FakeRelay(
        drop=drop_at_15,
        refuse=lambda index: (
            {"code": "authentication_failed", "retryable": False}
            if index == 1
            else None
        ),
    )
    async with relay(fake) as origin:
        ext, events = extension(origin)
        ext.RECONNECT_DELAYS = (0.05,)
        await ext.start_connection()
        for value in VALUES[:20]:
            await ext.send_audio(frame(block(value)), "s")
            await asyncio.sleep(0.005)
        await wait_until(lambda: ext._permanent_error is not None)
        await asyncio.sleep(0.3)
        await ext.stop_connection()
    assert ext._permanent_error.code == "authentication_failed"
    assert [
        (error["code"], error["vendor_info"]["code"])
        for error in payloads(events, "error")
    ] == [(int(ModuleErrorCode.FATAL_ERROR.value), "authentication_failed")]
    # No fresh session after the account was refused.
    assert len(fake.dials) == 2


@pytest.mark.asyncio
async def test_a_raw_route_never_reaches_error_events_or_logs():
    ext, events = extension("https://router.speko.dev")
    ext.client = MagicMock(is_ready=True)
    ext.ten_env.log_info.reset_mock()
    for kind in ("session.ready", "session.continued"):
        await ext._on_router_event(
            {
                "type": kind,
                "request_id": "req_1",
                "route": {
                    "provider": "p\nSECRET-MARK",
                    "model": "m",
                    "SECRET-MARK key": "x",
                },
                "replayed_ms": 0,
            }
        )
    logged = [
        str(call.args[0])
        for method in (
            ext.ten_env.log_info,
            ext.ten_env.log_warn,
            ext.ten_env.log_error,
        )
        for call in method.call_args_list
    ]
    assert "SECRET-MARK" not in json.dumps(events)
    assert not any("SECRET-MARK" in line for line in logged)
    assert ext._route == {"provider": "redacted", "model": "m"}


@pytest.mark.asyncio
async def test_stop_wins_over_an_in_flight_send_and_starts_no_dial():
    fake = FakeRelay(
        drop=lambda conn, event, info: conn == 0
        and event == "bytes"
        and info == 5 * BLOCK
    )
    async with relay(fake) as origin:
        ext, _ = extension(origin)
        ext.RECONNECT_DELAYS = (0.2,)
        await ext.start_connection()
        # The fifth block drops the socket: the session backs off 0.2 s
        # before it redials.
        for value in range(1, 6):
            assert await ext.send_audio(frame(block(value)), "s")
        # A send in flight holds the I/O lock while stop begins.
        await ext._io_lock.acquire()
        stopping = asyncio.create_task(ext.on_stop(ext.ten_env))
        await asyncio.sleep(1.0)
        ext._io_lock.release()
        await asyncio.wait_for(stopping, 5)
    assert len(fake.dials) == 1


@pytest.mark.asyncio
async def test_authentication_failed_in_an_active_session_is_fatal_and_final(
    monkeypatch,
):
    from speko_asr_python import continuation_compat

    slow_close = continuation_compat.ClientWebSocketResponse.close

    async def close(self):
        # The session closes its socket before the reader reports the
        # failure: frames sent meanwhile meet a closed session.
        await asyncio.sleep(0.2)
        await slow_close(self)

    monkeypatch.setattr(
        continuation_compat.ClientWebSocketResponse, "close", close
    )
    fake = FakeRelay()
    original = fake.handle

    async def handle(request):
        if fake.connections:
            return await original(request)
        ws = test_continuation.web.WebSocketResponse()
        await ws.prepare(request)
        message = await ws.receive()
        fake.dials.append(
            test_continuation.Dial(
                request.headers["Idempotency-Key"], message.data, 0
            )
        )
        fake.connections += 1
        await ws.send_json(
            {
                "type": "session.ready",
                "request_id": "req_0",
                "commit_ids": True,
                "continuation": True,
                "route": {"provider": "fixture", "model": "fixture-model"},
            }
        )
        await ws.receive()
        await ws.send_json(
            {
                "type": "error",
                "error": {"code": "authentication_failed", "retryable": False},
            }
        )
        await ws.close()
        return ws

    fake.handle = handle
    async with relay(fake) as origin:
        ext, events = extension(origin)
        ext.RECONNECT_DELAYS = (0.05,)
        await ext.start_connection()
        # Frames keep coming while the failure lands.
        for value in VALUES[:30]:
            await ext.send_audio(frame(block(value)), "s")
            await asyncio.sleep(0.002)
        await asyncio.sleep(0.5)
        await ext.stop_connection()
    assert ext._permanent_error is not None
    assert ext._permanent_error.code == "authentication_failed"
    assert [
        (error["code"], error["vendor_info"]["code"])
        for error in payloads(events, "error")
    ] == [(int(ModuleErrorCode.FATAL_ERROR.value), "authentication_failed")]
    assert len(fake.dials) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "token",
    [
        # Built here, so no key-shaped literal sits in the source.
        "sk_" + "live_" + "Fixture" * 4,
        "ghp_16c7e42f292c6912e7710c838347ae178b4a",
        "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0.sig",
    ],
)
async def test_a_token_shaped_route_value_is_never_logged(token):
    ext, events = extension("https://router.speko.dev")
    ext.client = MagicMock(is_ready=True)
    await ext._on_router_event(
        {
            "type": "session.continued",
            "request_id": "req_1",
            "route": {"provider": "deepgram", "model": token},
            "replayed_ms": 0,
        }
    )
    await ext._on_router_event(
        {"type": "session.gap", "from_ms": 0, "to_ms": 100}
    )
    logged = [
        str(call.args[0])
        for method in (
            ext.ten_env.log_info,
            ext.ten_env.log_warn,
            ext.ten_env.log_error,
        )
        for call in method.call_args_list
    ]
    assert token not in json.dumps(events)
    assert not any(token in line for line in logged)
    assert ext._route["provider"] == "deepgram"
    assert ext._route["model"] == "redacted"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "key, value",
    [
        ("model", "sk_speko_agent_fixture"),
        ("attempt_id", "sk_speko_agent_fixture"),
    ],
)
async def test_a_key_shaped_route_value_is_redacted(key, value):
    ext, events = extension("https://router.speko.dev")
    ext.client = MagicMock(is_ready=True)
    route = {"provider": "deepgram", "model": "nova-3", key: value}
    await ext._on_router_event(
        {
            "type": "session.continued",
            "request_id": "req_1",
            "route": route,
            "replayed_ms": 0,
        }
    )
    await ext._on_router_event(
        {"type": "session.gap", "from_ms": 0, "to_ms": 100}
    )
    logged = [
        str(call.args[0])
        for method in (
            ext.ten_env.log_info,
            ext.ten_env.log_warn,
            ext.ten_env.log_error,
        )
        for call in method.call_args_list
    ]
    assert value not in json.dumps(events)
    assert not any(value in line for line in logged)
    assert ext._route[key] == "redacted"


def session_frame(audio, session_id):
    item = frame(audio)
    item.get_property_to_json.return_value = (
        json.dumps({"session_id": session_id}),
        None,
    )
    return item


def received_ms(fake, connection):
    record = fake.received.get(connection) or []
    totals = [entry[-1] for entry in record if entry[0] == "bytes"]
    return (totals[-1] if totals else 0) * BLOCK_MS // BLOCK


@pytest.mark.asyncio
async def test_audio_a_refused_continuation_never_delivered_is_not_sent():
    fake = FakeRelay(
        drop=drop_at_15,
        refuse=lambda index: (
            {"code": "route_not_found", "retryable": False}
            if index == 1
            else None
        ),
    )
    async with relay(fake) as origin:
        ext, _ = extension(origin)
        ext.RECONNECT_DELAYS = (0.3,)
        await ext.start_connection()
        for value in range(1, 16):
            await ext.send_audio(frame(block(value)), "s")
            await asyncio.sleep(0.005)
        # The outage: these go to the replay log, then the continuation is
        # refused and they never reach a provider.
        for value in range(16, 21):
            await ext.send_audio(frame(block(value)), "s")
        await wait_until(lambda: len(fake.dials) >= 3 and ext.is_connected())
        await asyncio.sleep(0.2)
        await ext.stop_connection()
    delivered = received_ms(fake, 0) + received_ms(fake, 2)
    assert ext.audio_timeline.total_user_audio_duration == delivered


@pytest.mark.asyncio
async def test_a_session_change_during_a_redial_is_no_failure_under_a_ceiling():
    fake = FakeRelay(
        drop=drop_at_15,
        # The continuation's handshake hangs until B arrives.
        ready_delay=lambda index: 3.0 if index == 1 else 0.0,
    )
    async with relay(fake) as origin:
        ext, events = extension(origin, max_reconnect_attempts=1)
        ext.RECONNECT_DELAYS = (0.05,)
        await ext.start_connection()
        for value in range(1, 16):
            await ext._handle_audio_frame(
                ext.ten_env, session_frame(block(value), "A")
            )
            await asyncio.sleep(0.005)
        await wait_until(lambda: ext._reconnect_attempts == 1)
        await ext._handle_audio_frame(
            ext.ten_env, session_frame(block(16), "B")
        )
        # B abandons A's recovery for a fresh session: a new session is no
        # reason to spend another attempt, and its session.ready resets the
        # count.
        await wait_until(lambda: ext._reconnect_attempts == 0, 8.0)
        await ext.stop_connection()
    assert ext._permanent_error is None
    assert not [
        error
        for error in payloads(events, "error")
        if error["code"] == int(ModuleErrorCode.FATAL_ERROR.value)
    ]


@pytest.mark.asyncio
async def test_actual_send_counts_delivered_audio_only_and_never_goes_back():
    fake = FakeRelay(
        drop=drop_at_15,
        # The continuation answers late: audio queues meanwhile.
        ready_delay=lambda index: 0.6 if index == 1 else 0.0,
    )
    async with relay(fake) as origin:
        ext, _ = extension(origin)
        ext.RECONNECT_DELAYS = (0.05,)
        await ext.start_connection()
        for value in range(1, 16):
            await ext.send_audio(frame(block(value)), "s")
            await asyncio.sleep(0.005)
        for value in range(16, 21):
            await ext.send_audio(frame(block(value)), "s")
        samples = []
        for _ in range(60):
            samples.append(ext.audio_timeline.total_user_audio_duration)
            await asyncio.sleep(0.02)
        queued_view = samples[5]
        await ext.stop_connection()
    # While the five frames queue, only what the first socket got counts.
    assert queued_view == received_ms(fake, 0)
    # It only ever grows, and ends at the audio delivered once.
    assert samples == sorted(samples)
    assert samples[-1] == 2000


@pytest.mark.asyncio
async def test_a_stale_backoff_spends_no_attempt():
    from speko_asr_python.continuation import DialCancelled

    ext, _ = extension("https://router.speko.dev")
    ext.RECONNECT_DELAYS = (0.2,)
    backoff = asyncio.create_task(ext._before_redial())
    await asyncio.sleep(0.05)
    # The stream it belonged to is replaced meanwhile.
    ext._detach_client()
    ext._reconnect_attempts = 0
    with pytest.raises(DialCancelled):
        await backoff
    assert ext._reconnect_attempts == 0


@pytest.mark.asyncio
async def test_stop_during_a_write_keeps_the_frame_the_socket_got(monkeypatch):
    from speko_asr_python import continuation_compat

    original = continuation_compat.ClientWebSocketResponse.send_bytes
    in_write, release = asyncio.Event(), asyncio.Event()
    calls = []

    async def send_bytes(self, data):
        await original(self, data)
        calls.append(len(data))
        if len(calls) == 3:
            # Delivered, but the session has not recorded it yet.
            in_write.set()
            await release.wait()

    monkeypatch.setattr(
        continuation_compat.ClientWebSocketResponse, "send_bytes", send_bytes
    )
    fake = FakeRelay()
    async with relay(fake) as origin:
        ext, _ = extension(origin)
        await ext.start_connection()
        await ext.send_audio(frame(block(1)), "s")
        await ext.send_audio(frame(block(2)), "s")
        writing = asyncio.create_task(ext.send_audio(frame(block(3)), "s"))
        await in_write.wait()
        stopping = asyncio.create_task(ext.stop_connection())
        await asyncio.sleep(0.05)
        release.set()
        await asyncio.gather(writing, stopping)
    assert received_ms(fake, 0) == 300
    assert ext.audio_timeline.total_user_audio_duration == 300
    assert ext.audio_timeline.total_dropped_audio_duration == 0


@pytest.mark.asyncio
async def test_a_refused_continuation_leaves_the_fresh_session_its_attempt():
    fake = FakeRelay(
        drop=drop_at_15,
        refuse=lambda index: (
            {"code": "route_not_found", "retryable": False}
            if index == 1
            else None
        ),
    )
    async with relay(fake) as origin:
        ext, events = extension(origin, max_reconnect_attempts=1)
        ext.RECONNECT_DELAYS = (0.05,)
        await ext.start_connection()
        first = ext.client
        for value in range(1, 16):
            await ext.send_audio(frame(block(value)), "s")
            await asyncio.sleep(0.005)
        await wait_until(
            lambda: ext.is_connected() and ext.client is not first, 5.0
        )
        await ext.stop_connection()
    assert ext._permanent_error is None
    assert json.loads(fake.dials[2].configure)["continuation"] == {}


@pytest.mark.asyncio
async def test_on_stop_counts_the_frame_a_socket_got_during_stop(monkeypatch):
    from speko_asr_python import continuation_compat

    original = continuation_compat.ClientWebSocketResponse.send_bytes
    in_write, release = asyncio.Event(), asyncio.Event()
    calls = []

    async def send_bytes(self, data):
        calls.append(len(data))
        if len(calls) == 3:
            in_write.set()
            await release.wait()
        await original(self, data)

    monkeypatch.setattr(
        continuation_compat.ClientWebSocketResponse, "send_bytes", send_bytes
    )
    fake = FakeRelay()
    async with relay(fake) as origin:
        ext, events = extension(origin)
        await ext.start_connection()
        await ext.send_audio(frame(block(1)), "s")
        await ext.send_audio(frame(block(2)), "s")
        writing = asyncio.create_task(ext.send_audio(frame(block(3)), "s"))
        await in_write.wait()
        stopping = asyncio.create_task(ext.on_stop(ext.ten_env))
        await asyncio.sleep(0.05)
        release.set()
        await asyncio.gather(writing, stopping)
    assert received_ms(fake, 0) == 300
    assert ext.audio_timeline.total_user_audio_duration == 300
    sent = [
        payload["metrics"]["actual_send"]
        for kind, payload in events
        if kind == "metrics" and "actual_send" in payload.get("metrics", {})
    ]
    assert sent and sent[-1] == 300


@pytest.mark.asyncio
async def test_a_final_before_the_write_returns_keeps_its_duration(monkeypatch):
    from websockets.asyncio.client import ClientConnection

    original = ClientConnection.send

    async def slow_send(self, message, *args, **kwargs):
        await original(self, message, *args, **kwargs)
        if isinstance(message, bytes):
            # On the wire already; the write returns late.
            await asyncio.sleep(0.1)

    monkeypatch.setattr(ClientConnection, "send", slow_send)
    fake = FakeRelay(final_every=1)
    async with relay(fake) as origin:
        ext, events = extension(origin)
        await ext.start_connection()
        await ext.send_audio(frame(block(1)), "s")
        await asyncio.sleep(0.2)
        await ext.stop_connection()
    finals = [r for r in payloads(events, "asr_result") if r["final"]]
    assert finals and finals[0]["words"][0]["duration_ms"] == 100


def finalize_as(finalize_id, session_id):
    data = Data.create("asr_finalize")
    data.set_property_string("finalize_id", finalize_id)
    data.set_property_from_json(
        "metadata", json.dumps({"session_id": session_id})
    )
    return data


def gap_errors(events):
    return [
        error
        for error in payloads(events, "error")
        if (error.get("vendor_info") or {}).get("code") == "session_gap"
    ]


@pytest.mark.asyncio
async def test_a_session_change_ends_the_relay_session_and_starts_fresh():
    fake = FakeRelay(final_every=1000)
    async with relay(fake) as origin:
        ext, events = extension(origin)
        await ext.start_connection()
        for value, session in [(v, "A") for v in range(1, 6)] + [
            (v, "B") for v in range(6, 11)
        ]:
            await ext._handle_audio_frame(
                ext.ten_env, session_frame(block(value), session)
            )
            await asyncio.sleep(0.005)
        await ext.on_data(ext.ten_env, finalize_as("b", "B"))
        await asyncio.sleep(0.2)
        await ext.stop_connection()
    # Two relay sessions, the second a fresh one with B's audio only.
    assert len(fake.dials) == 2
    assert json.loads(fake.dials[1].configure)["continuation"] == {}
    assert received_ms(fake, 1) == 500
    owners = {
        word: result["metadata"].get("session_id")
        for result in payloads(events, "asr_result")
        if result["final"]
        for word in result["text"].split()
    }
    assert owners == {f"w{v}": "A" if v <= 5 else "B" for v in range(1, 11)}


@pytest.mark.asyncio
async def test_a_session_change_during_recovery_reports_one_gap_and_starts_fresh():
    fake = FakeRelay(drop=drop_at_15)
    async with relay(fake) as origin:
        ext, events = extension(origin)
        ext.RECONNECT_DELAYS = (0.3,)
        await ext.start_connection()
        for value in range(1, 16):
            await ext._handle_audio_frame(
                ext.ten_env, session_frame(block(value), "A")
            )
            await asyncio.sleep(0.005)
        await wait_until(lambda: ext.client.recovering)
        for value in range(16, 21):
            await ext._handle_audio_frame(
                ext.ten_env, session_frame(block(value), "B")
            )
            await asyncio.sleep(0.005)
        await ext.on_data(ext.ten_env, finalize_as("b", "B"))
        await asyncio.sleep(0.5)
        await ext.stop_connection()
    # The recovery is abandoned: no dial continues A's stream.
    assert all(
        json.loads(dial.configure)["continuation"] == {} for dial in fake.dials
    )
    assert len(gap_errors(events)) == 1
    assert received_ms(fake, 1) == 500
    for result in payloads(events, "asr_result"):
        session = result["metadata"].get("session_id")
        for word in result["text"].split():
            assert (session == "A") == (int(word[1:]) <= 15), (word, session)


@pytest.mark.asyncio
async def test_one_result_id_sequence_per_ten_session():
    fake = FakeRelay(final_every=1000)
    async with relay(fake) as origin:
        ext, events = extension(origin)
        await ext.start_connection()
        await ext._handle_audio_frame(ext.ten_env, session_frame(block(1), "A"))
        await asyncio.sleep(0.05)
        await ext.on_data(ext.ten_env, finalize_as("a1", "A"))
        await ext._handle_audio_frame(ext.ten_env, session_frame(block(2), "A"))
        await asyncio.sleep(0.05)
        # A's second turn ends with the session: its final drains under A.
        await ext._handle_audio_frame(ext.ten_env, session_frame(block(3), "B"))
        await asyncio.sleep(0.05)
        await ext.on_data(ext.ten_env, finalize_as("b", "B"))
        await asyncio.sleep(0.2)
        await ext.stop_connection()
    results = {
        (result["text"], result["final"]): result
        for result in payloads(events, "asr_result")
    }
    first, second = results[("w1", True)], results[("w2", True)]
    assert second["metadata"]["session_id"] == "A"
    assert second["id"] == results[("w2", False)]["id"] != first["id"]
    b_ids = {
        result["id"]
        for result in payloads(events, "asr_result")
        if result["metadata"].get("session_id") == "B"
    }
    assert b_ids and not b_ids & {first["id"], second["id"]}


@pytest.mark.asyncio
async def test_a_continuation_without_commit_ids_leaves_the_fresh_session_its_attempt():
    fake = FakeRelay(drop=drop_at_15)
    async with relay(fake) as origin:
        ext, events = extension(origin, max_reconnect_attempts=1)
        ext.RECONNECT_DELAYS = (0.05,)
        await ext.start_connection()
        first = ext.client
        # The continuation's session.ready will not promise commit ids.
        fake.commit_ids = False
        for value in range(1, 16):
            await ext.send_audio(frame(block(value)), "s")
            await asyncio.sleep(0.005)
        await wait_until(
            lambda: ext.client is not first and len(fake.dials) >= 3, 5.0
        )
        await asyncio.sleep(0.2)
        await ext.stop_connection()
    assert ext._permanent_error is None
    assert json.loads(fake.dials[2].configure)["continuation"] == {}


@pytest.mark.asyncio
async def test_actual_send_never_counts_a_write_in_flight(monkeypatch):
    from speko_asr_python import continuation_compat

    original = continuation_compat.ClientWebSocketResponse._send
    in_write, release = asyncio.Event(), asyncio.Event()
    calls = []

    async def send(self, data):
        calls.append(len(data))
        if len(calls) == 2:
            in_write.set()
            await release.wait()
            raise ConnectionResetError("Speko ASR socket closed")
        await original(self, data)

    monkeypatch.setattr(
        continuation_compat.ClientWebSocketResponse, "_send", send
    )
    fake = FakeRelay()
    async with relay(fake) as origin:
        ext, events = extension(origin)
        ext.RECONNECT_DELAYS = (0.05,)
        await ext.start_connection()
        await ext.send_audio(frame(block(1)), "s")
        await asyncio.sleep(0.05)
        writing = asyncio.create_task(ext.send_audio(frame(block(2)), "s"))
        await in_write.wait()
        # The write hangs: its audio is in flight, not delivered.
        samples = [ext.audio_timeline.total_user_audio_duration]
        release.set()
        for _ in range(20):
            await asyncio.sleep(0.01)
            samples.append(ext.audio_timeline.total_user_audio_duration)
        await writing
        await ext.stop_connection()
    assert samples[0] == 100
    assert samples == sorted(samples)


def status_events(events):
    return [
        payload
        for _, payload in events
        if isinstance(payload, dict)
        and "current" in payload
        and "last" in payload
    ]


@pytest.mark.asyncio
async def test_a_final_waiting_during_the_write_survives_the_session_change(
    monkeypatch,
):
    from websockets.asyncio.client import ClientConnection

    original = ClientConnection.send

    async def slow_send(self, message, *args, **kwargs):
        await original(self, message, *args, **kwargs)
        if isinstance(message, bytes):
            # On the wire; its final arrives before the write returns.
            await asyncio.sleep(0.1)

    monkeypatch.setattr(ClientConnection, "send", slow_send)
    fake = FakeRelay(final_every=1)
    async with relay(fake) as origin:
        ext, events = extension(origin)
        await ext.start_connection()
        await ext._handle_audio_frame(ext.ten_env, session_frame(block(1), "A"))
        await asyncio.sleep(0.2)
        # A's next frame is being written (the consumer holds the metadata
        # lock) when its final arrives; B's frame is queued behind it.
        await ext._metadata_lock.acquire()
        await ext.send_audio(session_frame(block(2), "A"), "A")
        await asyncio.sleep(0.05)
        ext._metadata_lock.release()
        await ext._handle_audio_frame(ext.ten_env, session_frame(block(3), "B"))
        await asyncio.sleep(0.3)
        await ext.stop_connection()
    results = [
        (result["text"], result["final"], result["metadata"].get("session_id"))
        for result in payloads(events, "asr_result")
    ]
    # The result that waited on the lock (here w2's interim, ahead of its
    # final) is still reported, under A.
    assert ("w2", False, "A") in results
    assert ("w2", True, "A") in results


@pytest.mark.asyncio
async def test_after_a_refused_continuation_b_never_takes_a_result_id_of_a():
    fake = FakeRelay(
        final_every=1000,
        drop=drop_at_15,
        refuse=lambda index: (
            {"code": "route_not_found", "retryable": False}
            if index == 1
            else None
        ),
    )
    async with relay(fake) as origin:
        ext, events = extension(origin)
        ext.RECONNECT_DELAYS = (0.3,)
        await ext.start_connection()
        first = ext.client
        for value in range(1, 16):
            await ext._handle_audio_frame(
                ext.ten_env, session_frame(block(value), "A")
            )
            await asyncio.sleep(0.005)
        # A's client is detached after the refusal; B buffers meanwhile.
        await wait_until(lambda: ext.client is not first)
        for value in range(16, 19):
            await ext._handle_audio_frame(
                ext.ten_env, session_frame(block(value), "B")
            )
        await wait_until(ext.is_connected)
        while not ext.audio_frames_queue.empty():
            await ext._handle_audio_frame(
                ext.ten_env, ext.audio_frames_queue.get_nowait()
            )
        await ext.on_data(ext.ten_env, finalize_as("b", "B"))
        await asyncio.sleep(0.3)
        await ext.stop_connection()
    ids = {"A": set(), "B": set()}
    for result in payloads(events, "asr_result"):
        ids[result["metadata"].get("session_id")].add(result["id"])
    assert ids["A"] and ids["B"]
    assert not ids["A"] & ids["B"]


@pytest.mark.asyncio
async def test_the_fresh_stream_for_b_reports_its_connection_under_b():
    fake = FakeRelay(final_every=1000)
    async with relay(fake) as origin:
        ext, events = extension(origin)
        await ext.start_connection()
        await ext._handle_audio_frame(ext.ten_env, session_frame(block(1), "A"))
        seen = len(events)
        await ext._handle_audio_frame(ext.ten_env, session_frame(block(2), "B"))
        await asyncio.sleep(0.1)
        await ext.stop_connection()
    later = [payload for _, payload in events[seen:]]
    connection = [p for p in status_events(events[seen:])] + [
        p
        for p in later
        if isinstance(p, dict) and "connect_delay" in p.get("metrics", {})
    ]
    assert connection
    assert {p["metadata"].get("session_id") for p in connection} == {"B"}


@pytest.mark.asyncio
async def test_an_abandoned_recovery_leaves_b_its_own_attempts():
    def drop(conn, event, info):
        # A drops at 15 blocks; B's first handshake fails once.
        return drop_at_15(conn, event, info) or (
            conn == 2 and event == "configure"
        )

    fake = FakeRelay(
        drop=drop,
        # A's continuation hangs until B arrives.
        ready_delay=lambda index: 3.0 if index == 1 else 0.0,
    )
    async with relay(fake) as origin:
        ext, events = extension(origin, max_reconnect_attempts=1)
        ext.RECONNECT_DELAYS = (0.05,)
        await ext.start_connection()
        for value in range(1, 16):
            await ext._handle_audio_frame(
                ext.ten_env, session_frame(block(value), "A")
            )
            await asyncio.sleep(0.005)
        await wait_until(lambda: ext._reconnect_attempts == 1)
        await ext._handle_audio_frame(
            ext.ten_env, session_frame(block(16), "B")
        )
        await wait_until(
            lambda: ext.is_connected() or ext._permanent_error is not None,
            5.0,
        )
        await ext.stop_connection()
    assert ext._permanent_error is None


@pytest.mark.asyncio
async def test_a_session_change_before_recovery_starts_reports_the_gap(
    monkeypatch,
):
    from speko_asr_python.continuation import ContinuingSpeechSession

    original = ContinuingSpeechSession._recover
    dropped = asyncio.Event()

    async def late_recover(self, cause, *args):
        # The socket is closed, but recovering is not set yet.
        dropped.set()
        await asyncio.sleep(0.5)
        async for item in original(self, cause, *args):
            yield item

    monkeypatch.setattr(ContinuingSpeechSession, "_recover", late_recover)
    fake = FakeRelay(final_every=1000, drop=drop_at_15)
    async with relay(fake) as origin:
        ext, events = extension(origin)
        await ext.start_connection()
        for value in range(1, 16):
            await ext._handle_audio_frame(
                ext.ten_env, session_frame(block(value), "A")
            )
            await asyncio.sleep(0.005)
        await asyncio.wait_for(dropped.wait(), 5.0)
        assert not ext.client.recovering
        await ext._handle_audio_frame(
            ext.ten_env, session_frame(block(16), "B")
        )
        await asyncio.sleep(0.2)
        await ext.stop_connection()
    assert len(gap_errors(events)) == 1


@pytest.mark.asyncio
async def test_audio_a_fast_final_covered_is_no_gap_at_the_session_change(
    monkeypatch,
):
    from websockets.asyncio.client import ClientConnection

    original = ClientConnection.send

    async def slow_send(self, message, *args, **kwargs):
        await original(self, message, *args, **kwargs)
        if isinstance(message, bytes):
            await asyncio.sleep(0.1)

    monkeypatch.setattr(ClientConnection, "send", slow_send)
    fake = FakeRelay(
        final_every=1,
        # Dropped right after the final for the second block.
        drop=lambda conn, event, info: conn == 0
        and event == "final"
        and info == 2,
    )
    async with relay(fake) as origin:
        ext, events = extension(origin)
        ext.RECONNECT_DELAYS = (1.0,)
        await ext.start_connection()
        await ext._handle_audio_frame(ext.ten_env, session_frame(block(1), "A"))
        # Sent directly: the final for it is read while the write is still
        # in flight, so it covers audio the session has not recorded yet.
        await ext.send_audio(session_frame(block(2), "A"), "A")
        await wait_until(lambda: ext.client.recovering)
        await ext._handle_audio_frame(ext.ten_env, session_frame(block(3), "B"))
        await asyncio.sleep(0.2)
        await ext.stop_connection()
    finals = [r["text"] for r in payloads(events, "asr_result") if r["final"]]
    assert "w2" in finals
    assert gap_errors(events) == []


def ttlw_metrics(events):
    return [
        payload
        for kind, payload in events
        if kind == "metrics" and "ttlw" in payload.get("metrics", {})
    ]


@pytest.mark.asyncio
async def test_a_404_on_the_continuation_leaves_the_fresh_session_its_attempt(
    monkeypatch,
):
    from websockets.exceptions import InvalidStatus

    from speko_asr_python.client import SpekoASRClient

    original = SpekoASRClient._open_socket
    opened = []

    async def open_socket(self, key):
        opened.append(key)
        if len(opened) == 2:
            response = MagicMock(status_code=404, reason_phrase="Not Found")
            response.body = b""
            raise InvalidStatus(response)
        return await original(self, key)

    monkeypatch.setattr(SpekoASRClient, "_open_socket", open_socket)
    fake = FakeRelay(drop=drop_at_15)
    async with relay(fake) as origin:
        ext, events = extension(origin, max_reconnect_attempts=1)
        ext.RECONNECT_DELAYS = (0.05,)
        await ext.start_connection()
        first = ext.client
        for value in range(1, 16):
            await ext.send_audio(frame(block(value)), "s")
            await asyncio.sleep(0.005)
        await wait_until(
            lambda: (ext.is_connected() and ext.client is not first)
            or ext._permanent_error is not None,
            5.0,
        )
        await ext.stop_connection()
    assert ext._permanent_error is None
    assert len(opened) == 3


@pytest.mark.asyncio
async def test_a_final_covering_audio_in_flight_is_not_repeated_after_a_drop(
    monkeypatch,
):
    from websockets.asyncio.client import ClientConnection

    original = ClientConnection.send

    async def slow_send(self, message, *args, **kwargs):
        await original(self, message, *args, **kwargs)
        if isinstance(message, bytes):
            # On the wire; its final arrives before the write returns.
            await asyncio.sleep(0.1)

    monkeypatch.setattr(ClientConnection, "send", slow_send)
    fake = FakeRelay(
        final_every=1,
        drop=lambda conn, event, info: conn == 0
        and event == "final"
        and info == 2,
    )
    async with relay(fake) as origin:
        ext, events = extension(origin)
        ext.RECONNECT_DELAYS = (0.05,)
        await ext.start_connection()
        await ext.send_audio(frame(block(1)), "s")
        await asyncio.sleep(0.2)
        await ext.send_audio(frame(block(2)), "s")
        await asyncio.sleep(0.3)
        # Nothing is left to replay; the next audio continues the stream.
        await ext.send_audio(frame(block(3)), "s")
        await wait_until(lambda: len(fake.dials) == 2 and ext.is_connected())
        await asyncio.sleep(0.5)
        await ext.stop_connection()
    # The final covered w2 while its write was on the wire: the replay starts
    # after it, so w2 is neither re-sent nor reported again, and the seam is
    # exact (no gap).
    assert (
        json.loads(fake.dials[1].configure)["continuation"]["audio_offset_ms"]
        == 2 * BLOCK_MS
    )
    results = [(r["text"], r["final"]) for r in payloads(events, "asr_result")]
    assert results.count(("w2", True)) == 1, results
    assert results.count(("w2", False)) == 1, results
    assert not gap_errors(events)


@pytest.mark.asyncio
async def test_a_final_covering_a_failed_write_is_not_repeated_after_the_drop(
    monkeypatch,
):
    from websockets.asyncio.client import ClientConnection
    from websockets.exceptions import ConnectionClosedError

    original = ClientConnection.send
    writes = []

    async def failing_send(self, message, *args, **kwargs):
        await original(self, message, *args, **kwargs)
        if isinstance(message, bytes):
            writes.append(len(message))
            if len(writes) == 2:
                # On the wire, yet the write fails before its final arrives.
                raise ConnectionClosedError(None, None)

    monkeypatch.setattr(ClientConnection, "send", failing_send)
    fake = FakeRelay(
        final_every=1,
        timed=False,
        drop=lambda conn, event, info: conn == 0
        and event == "final"
        and info == 2,
    )
    async with relay(fake) as origin:
        ext, events = extension(origin)
        ext.RECONNECT_DELAYS = (0.05,)
        await ext.start_connection()
        await ext.send_audio(frame(block(1)), "s")
        await asyncio.sleep(0.2)
        await ext.send_audio(frame(block(2)), "s")
        await asyncio.sleep(0.3)
        # Nothing is left to replay; the next audio continues the stream.
        await ext.send_audio(frame(block(3)), "s")
        await wait_until(lambda: len(fake.dials) == 2 and ext.is_connected())
        await asyncio.sleep(0.5)
        await ext.stop_connection()
    # The final covered w2 although its write failed: the replay starts
    # after it, and w2 is final once.
    assert (
        json.loads(fake.dials[1].configure)["continuation"]["audio_offset_ms"]
        == 2 * BLOCK_MS
    )
    finals = [r["text"] for r in payloads(events, "asr_result") if r["final"]]
    assert finals.count("w2") == 1, finals


@pytest.mark.asyncio
async def test_a_late_finalize_of_a_never_commits_bs_stream():
    fake = FakeRelay(final_every=1000)
    async with relay(fake) as origin:
        ext, events = extension(origin)
        await ext.start_connection()
        await ext._handle_audio_frame(ext.ten_env, session_frame(block(1), "A"))
        await ext._handle_audio_frame(ext.ten_env, session_frame(block(2), "B"))
        await asyncio.sleep(0.05)
        # A's finalize arrives after B's stream has started.
        await ext.on_data(ext.ten_env, finalize_as("a", "A"))
        await asyncio.sleep(0.1)
        early = [
            r["text"] for r in payloads(events, "asr_result") if r["final"]
        ]
        await ext.on_data(ext.ten_env, finalize_as("b", "B"))
        await asyncio.sleep(0.1)
        await ext.stop_connection()
    assert "w2" not in early
    assert [entry for entry in fake.received[1] if entry[0] == "commit"] == [
        ("commit", BLOCK)
    ]
    finals = {
        r["text"]: r["metadata"].get("session_id")
        for r in payloads(events, "asr_result")
        if r["final"]
    }
    assert finals == {"w1": "A", "w2": "B"}


@pytest.mark.asyncio
async def test_a_late_finalize_of_a_keeps_bs_result_id():
    fake = FakeRelay(final_every=1000)
    async with relay(fake) as origin:
        ext, events = extension(origin)
        await ext.start_connection()
        await ext._handle_audio_frame(ext.ten_env, session_frame(block(1), "A"))
        await ext._handle_audio_frame(ext.ten_env, session_frame(block(2), "B"))
        await wait_until(
            lambda: any(
                r["text"] == "w2" for r in payloads(events, "asr_result")
            )
        )
        # A's finalize arrives between B's interim and B's final.
        await ext.on_data(ext.ten_env, finalize_as("a", "A"))
        await asyncio.sleep(0.1)
        await ext.on_data(ext.ten_env, finalize_as("b", "B"))
        await asyncio.sleep(0.1)
        await ext.stop_connection()
    w2 = [r for r in payloads(events, "asr_result") if r["text"] == "w2"]
    assert [r["final"] for r in w2] == [False, True]
    assert w2[0]["id"] == w2[1]["id"]
    ends = payloads(events, "asr_finalize_end")
    assert [end["finalize_id"] for end in ends] == ["a", "b"]
    assert ends[0]["metadata"]["session_id"] == "A"
    # A's finalize ended no turn of B: no TTLW of its own.
    assert len(ttlw_metrics(events)) == 1


@pytest.mark.asyncio
async def test_a_late_finalize_of_a_keeps_the_audio_b_holds_while_disconnected():
    fake = FakeRelay(
        final_every=1000,
        # B's first dial is refused, so B's audio waits in the buffer.
        refuse=lambda index: (
            {"code": "provider_unavailable", "retryable": True}
            if index == 1
            else None
        ),
    )
    async with relay(fake) as origin:
        ext, events = extension(origin)
        ext.RECONNECT_DELAYS = (0.3,)
        await ext.start_connection()
        await ext._handle_audio_frame(ext.ten_env, session_frame(block(1), "A"))
        await ext._handle_audio_frame(ext.ten_env, session_frame(block(2), "B"))
        await wait_until(lambda: len(fake.dials) == 2)
        assert not ext.is_connected()
        await ext.on_data(ext.ten_env, finalize_as("a", "A"))
        await wait_until(lambda: len(fake.dials) == 3 and ext.is_connected())
        # The base consumer's part: the held frames go out after ready.
        while not ext.audio_frames_queue.empty():
            held = ext.audio_frames_queue.get_nowait()
            await ext._handle_audio_frame(ext.ten_env, held)
        await ext.on_data(ext.ten_env, finalize_as("b", "B"))
        await asyncio.sleep(0.2)
        await ext.stop_connection()
    owners = {
        r["text"]: r["metadata"].get("session_id")
        for r in payloads(events, "asr_result")
        if r["final"]
    }
    assert owners == {"w1": "A", "w2": "B"}, owners


@pytest.mark.asyncio
async def test_a_refused_continuation_reports_the_gap_even_when_b_comes_later():
    fake = FakeRelay(
        final_every=1000,
        drop=drop_at_15,
        refuse=lambda index: (
            {"code": "route_not_found", "retryable": False}
            if index == 1
            else None
        ),
    )
    async with relay(fake) as origin:
        ext, events = extension(origin)
        ext.RECONNECT_DELAYS = (0.05,)
        await ext.start_connection()
        first = ext.client
        for value in range(1, 16):
            await ext._handle_audio_frame(
                ext.ten_env, session_frame(block(value), "A")
            )
            await asyncio.sleep(0.005)
        await wait_until(lambda: ext.client is not first and ext.is_connected())
        await ext._handle_audio_frame(
            ext.ten_env, session_frame(block(16), "B")
        )
        await asyncio.sleep(0.1)
        await ext.stop_connection()
    gaps = gap_errors(events)
    assert len(gaps) == 1
    assert gaps[0]["metadata"]["session_id"] == "A"


@pytest.mark.asyncio
async def test_a_gap_over_queued_audio_starts_where_the_finals_ended():
    fake = FakeRelay(
        final_every=1,
        # Dropped after the final for the first block; the continuation
        # hangs, so later audio only queues.
        drop=lambda conn, event, info: conn == 0
        and event == "final"
        and info == 1,
        ready_delay=lambda index: 3.0 if index == 1 else 0.0,
    )
    async with relay(fake) as origin:
        ext, events = extension(origin)
        ext.RECONNECT_DELAYS = (0.05,)
        await ext.start_connection()
        await ext._handle_audio_frame(ext.ten_env, session_frame(block(1), "A"))
        await wait_until(lambda: ext.client.recovering)
        for value in range(2, 7):
            await ext._handle_audio_frame(
                ext.ten_env, session_frame(block(value), "A")
            )
        await ext._handle_audio_frame(ext.ten_env, session_frame(block(7), "B"))
        await asyncio.sleep(0.1)
        await ext.stop_connection()
    (gap,) = gap_errors(events)
    assert "100-600 ms" in gap["message"], gap["message"]


@pytest.mark.asyncio
async def test_a_commit_the_router_never_answered_reports_no_ttlw():
    fake = FakeRelay()

    async def handle(request):
        ws = test_continuation.web.WebSocketResponse()
        await ws.prepare(request)
        message = await ws.receive()
        fake.dials.append(
            test_continuation.Dial(
                request.headers["Idempotency-Key"], message.data, 0
            )
        )
        await ws.send_json(
            {
                "type": "session.ready",
                "request_id": "req_0",
                "commit_ids": True,
                "continuation": True,
                "route": {"provider": "fixture", "model": "fixture-model"},
            }
        )
        async for message in ws:
            if message.type is test_continuation.aiohttp.WSMsgType.BINARY:
                continue
            if json.loads(message.data)["type"] == "input.commit":
                # Closed without answering the commit.
                await ws.send_json(
                    {"type": "session.closed", "usage": {"duration_ms": 100}}
                )
                await ws.close()
                break
        return ws

    fake.handle = handle
    async with relay(fake) as origin:
        ext, events = extension(origin)
        await ext.start_connection()
        await ext._handle_audio_frame(ext.ten_env, session_frame(block(1), "s"))
        await ext.on_data(ext.ten_env, finalize_as("a", "s"))
        await asyncio.sleep(0.1)
        await ext.stop_connection()
    assert payloads(events, "asr_finalize_end")
    assert ttlw_metrics(events) == []


@pytest.mark.asyncio
async def test_a_new_session_during_the_old_cleanup_keeps_its_attempt():
    ext, events = extension(
        "https://router.speko.dev", max_reconnect_attempts=1
    )
    ext.RECONNECT_DELAYS = (0.05,)
    ext._connection_requested = True
    # A spent its one attempt; its task is still closing a failed client.
    ext._reconnect_attempts = 1

    async def slow_close(*, drain=False):
        await asyncio.sleep(0.3)

    ext._retired_clients.append(
        MagicMock(
            close=AsyncMock(side_effect=slow_close),
        )
    )

    async def start_connection():
        ext.client = MagicMock(
            is_ready=True, continuing=False, close=AsyncMock()
        )

    ext.start_connection = AsyncMock(side_effect=start_connection)
    ext._frame_session = "A"
    reconnect = asyncio.create_task(ext._reconnect())
    await asyncio.sleep(0.1)
    # B arrives meanwhile: its own budget.
    await ext._handle_audio_frame(ext.ten_env, session_frame(block(1), "B"))
    await reconnect
    assert ext._permanent_error is None
    assert ext.start_connection.await_count == 1


@pytest.mark.asyncio
async def test_a_frame_a_final_confirmed_counts_even_when_its_write_failed(
    monkeypatch,
):
    from speko_asr_python import continuation_compat

    original = continuation_compat.ClientWebSocketResponse._send
    writes = []

    async def send(self, data):
        writes.append(len(data))
        await original(self, data)
        if len(writes) == 3:
            # On the wire and finalized; then the socket dies mid-write.
            await asyncio.sleep(0.1)
            self._abort()
            raise ConnectionResetError("Speko ASR socket closed")

    monkeypatch.setattr(
        continuation_compat.ClientWebSocketResponse, "_send", send
    )
    fake = FakeRelay(final_every=1)
    async with relay(fake) as origin:
        ext, events = extension(origin)
        ext.RECONNECT_DELAYS = (0.05,)
        await ext.start_connection()
        for value in (1, 2, 3):
            await ext.send_audio(frame(block(value)), "s")
            await asyncio.sleep(0.15)
        await ext.send_audio(frame(block(4)), "s")
        await wait_until(lambda: len(fake.dials) == 2 and ext.is_connected())
        await asyncio.sleep(0.3)
        await ext.stop_connection()
    assert ext.audio_timeline.total_user_audio_duration == 400
    finals = {
        r["text"]: (r["start_ms"], r["duration_ms"])
        for r in payloads(events, "asr_result")
        if r["final"]
    }
    assert finals.get("w4") == (300, 100), finals


@pytest.mark.asyncio
async def test_a_stale_refusal_never_resets_the_budget_after_transient_failures(
    monkeypatch,
):
    from websockets.exceptions import InvalidStatus

    from speko_asr_python.client import SpekoASRClient

    original = SpekoASRClient._open_socket
    opened = []

    async def open_socket(self, key):
        opened.append(key)
        if len(opened) == 1:
            return await original(self, key)
        if len(opened) == 2:
            response = MagicMock(status_code=409, reason_phrase="Conflict")
            response.body = json.dumps(
                {
                    "error": {
                        "code": "request_already_started",
                        "retryable": False,
                    }
                }
            ).encode()
            raise InvalidStatus(response)
        raise OSError("unreachable")

    monkeypatch.setattr(SpekoASRClient, "_open_socket", open_socket)
    fake = FakeRelay(drop=drop_at_15)
    async with relay(fake) as origin:
        ext, events = extension(origin, max_reconnect_attempts=4)
        ext.RECONNECT_DELAYS = (0.01,)
        await ext.start_connection()
        for value in range(1, 16):
            await ext.send_audio(frame(block(value)), "s")
            await asyncio.sleep(0.005)
        await wait_until(lambda: ext._permanent_error is not None, 20.0)
        await ext.stop_connection()
    assert ext._permanent_error.code == "retry_exhausted"
    # The first session and four attempts, however they were spent.
    assert len(opened) == 5, len(opened)


@pytest.mark.asyncio
async def test_a_409_on_the_last_continuation_attempt_spends_no_extra_budget(
    monkeypatch,
):
    from websockets.exceptions import InvalidStatus

    from speko_asr_python.client import SpekoASRClient

    original = SpekoASRClient._open_socket
    opened = []

    async def open_socket(self, key):
        opened.append(key)
        if len(opened) == 1:
            return await original(self, key)
        if len(opened) == 4:
            response = MagicMock(status_code=409, reason_phrase="Conflict")
            response.body = json.dumps(
                {
                    "error": {
                        "code": "request_already_started",
                        "retryable": False,
                    }
                }
            ).encode()
            raise InvalidStatus(response)
        raise OSError("unreachable")

    monkeypatch.setattr(SpekoASRClient, "_open_socket", open_socket)
    fake = FakeRelay(drop=drop_at_15)
    async with relay(fake) as origin:
        ext, events = extension(origin, max_reconnect_attempts=3)
        ext.RECONNECT_DELAYS = (0.01,)
        await ext.start_connection()
        for value in range(1, 16):
            await ext.send_audio(frame(block(value)), "s")
            await asyncio.sleep(0.005)
        await wait_until(lambda: ext._permanent_error is not None, 20.0)
        await ext.stop_connection()
    assert ext._permanent_error.code == "retry_exhausted"
    assert len(opened) == 4, len(opened)


async def run_drop_without_covered_ms(continuation):
    """A relay that never sends covered_ms drops after its second final."""
    fake = FakeRelay(
        final_every=1,
        covered=False,
        drop=lambda conn, event, info: conn == 0
        and event == "final"
        and info == 2,
    )
    async with relay(fake) as origin:
        ext, events = extension(origin, continuation=continuation)
        ext.RECONNECT_DELAYS = (0.05,)
        await ext.start_connection()
        for value in range(1, 6):
            await ext.send_audio(frame(block(value)), "s")
            await asyncio.sleep(0.15)
        await wait_until(lambda: len(fake.dials) == 2 and ext.is_connected())
        for value in range(6, 9):
            await ext.send_audio(frame(block(value)), "s")
            await asyncio.sleep(0.05)
        await ext.on_data(ext.ten_env, finalize_data("end"))
        await asyncio.sleep(0.2)
        await ext.stop_connection()
    configures = [json.loads(dial.configure) for dial in fake.dials]
    seen = project(events)
    return configures, seen


@pytest.mark.asyncio
async def test_auto_without_covered_ms_drops_like_continuation_off():
    plain_configures, plain = await run_drop_without_covered_ms(False)
    auto_configures, auto = await run_drop_without_covered_ms("auto")
    # Same TEN output: the drop starts a fresh session, as with false.
    assert auto == plain
    assert len(auto_configures) == len(plain_configures) == 2
    # The ask still goes out, but the second session continues nothing.
    assert [c.get("continuation") for c in auto_configures] == [{}, {}]
    assert "continuation" not in plain_configures[0]


@pytest.mark.asyncio
async def test_auto_with_covered_ms_continues():
    fake = FakeRelay(
        final_every=1,
        drop=lambda conn, event, info: conn == 0
        and event == "final"
        and info == 2,
    )
    async with relay(fake) as origin:
        ext, events = extension(origin, continuation="auto")
        ext.RECONNECT_DELAYS = (0.05,)
        await ext.start_connection()
        for value in range(1, 4):
            await ext.send_audio(frame(block(value)), "s")
            await asyncio.sleep(0.15)
        await wait_until(lambda: len(fake.dials) == 2 and ext.is_connected())
        await asyncio.sleep(0.3)
        await ext.stop_connection()
    second = json.loads(fake.dials[1].configure)["continuation"]
    assert second.get("audio_offset_ms") == 2 * BLOCK_MS
    assert final_words(events) == ["w1", "w2", "w3"]


@pytest.mark.parametrize(
    "value, expected",
    [(None, "auto"), ("auto", "auto"), (True, True), (False, False)],
)
def test_continuation_param_is_auto_true_or_false(value, expected):
    params = {"api_key": "test-secret-key-long"}
    if value is not None:
        params["continuation"] = value
    config = SpekoASRConfig(params=params)
    config.update_params()
    assert config.continuation == expected


def test_an_unknown_continuation_value_is_refused():
    config = SpekoASRConfig(
        params={"api_key": "test-secret-key-long", "continuation": "sometimes"}
    )
    with pytest.raises(ValueError):
        config.update_params()


def project(events):
    """What TEN got, comparable across runs: result ids as their order of
    first use, times, sessions, metric names, errors and statuses."""
    ids: dict[str, int] = {}
    seen = []
    for name, payload in events:
        if name == "asr_result":
            seen.append(
                (
                    name,
                    payload["text"],
                    payload["final"],
                    payload["start_ms"],
                    payload["duration_ms"],
                    ids.setdefault(payload["id"], len(ids)),
                    (payload.get("metadata") or {}).get("session_id"),
                )
            )
        elif name == "metrics":
            seen.append((name, tuple(sorted(payload.get("metrics", {})))))
        elif name in {"error", "asr_finalize_end"} or name.startswith(
            "connection"
        ):
            seen.append(
                (
                    name,
                    (payload.get("vendor_info") or {}).get("code"),
                    payload.get("code"),
                    payload.get("finalize_id"),
                )
            )
    return seen


async def run_untimed_turns(continuation):
    # No covered_ms and no word times: the first turn is silence answered
    # with an empty final, the second is words answered untimed.
    fake = FakeRelay(final_every=1000, timed=False, covered=False)
    async with relay(fake) as origin:
        ext, events = extension(origin, continuation=continuation)
        await ext.start_connection()
        # Paced, so each interim is read after its own frame in both modes.
        for _ in range(10):
            await ext.send_audio(frame(block(0)), "s")
            await asyncio.sleep(0.02)
        await ext.on_data(ext.ten_env, finalize_data("one"))
        for value in range(1, 11):
            await ext.send_audio(frame(block(value)), "s")
            await asyncio.sleep(0.02)
        await ext.on_data(ext.ten_env, finalize_data("two"))
        await asyncio.sleep(0.1)
        await ext.stop_connection()
    return project(events)


@pytest.mark.asyncio
async def test_auto_before_covered_ms_times_an_untimed_turn_like_false():
    plain = await run_untimed_turns(False)
    auto = await run_untimed_turns("auto")
    assert auto == plain
    second = [r for r in plain if r[0] == "asr_result" and r[2]][-1]
    assert (second[3], second[4]) == (1000, 1000)


class LateRelay:
    """Answers the first commit only once the next turn's audio comes: after
    that turn's first interim."""

    def __init__(self) -> None:
        self.dials: list[dict] = []

    async def handle(self, request) -> None:
        ws = test_continuation.web.WebSocketResponse()
        await ws.prepare(request)
        configure = json.loads((await ws.receive()).data)
        self.dials.append(configure)
        ready = {
            "type": "session.ready",
            "request_id": "req_0",
            "route": {"provider": "fixture", "model": "fixture-model"},
            "commit_ids": True,
        }
        if isinstance(configure.get("continuation"), dict):
            ready["continuation"] = True
        await ws.send_json(ready)
        words: list[str] = []
        held = None
        commits = 0
        async for message in ws:
            if isinstance(message.data, bytes):
                value = struct.unpack("<h", message.data[:2])[0]
                words.append(f"w{value}")
                await ws.send_json(
                    {"type": "transcript.delta", "text": " ".join(words)}
                )
                if held is not None:
                    await ws.send_json(held)
                    held = None
                continue
            control = json.loads(message.data)
            if control["type"] != "input.commit":
                continue
            commits += 1
            final = {
                "type": "transcript.final",
                "text": " ".join(words),
                "commit_id": control.get("commit_id"),
            }
            words = []
            if commits == 1:
                held = final
            else:
                await ws.send_json(final)


async def run_late_answer(continuation):
    fake = LateRelay()
    async with relay(fake) as origin:
        ext, events = extension(
            origin, continuation=continuation, finalize_timeout_sec=0.3
        )
        await ext.start_connection()
        await ext.send_audio(frame(block(1)), "s")
        await ext.on_data(ext.ten_env, finalize_data("one"))
        await ext.send_audio(frame(block(2)), "s")
        await asyncio.sleep(0.1)
        await ext.on_data(ext.ten_env, finalize_data("two"))
        await asyncio.sleep(0.1)
        await ext.stop_connection()
    return project(events)


@pytest.mark.asyncio
async def test_auto_before_covered_ms_reports_a_late_answer_like_false():
    plain = await run_late_answer(False)
    auto = await run_late_answer("auto")
    assert auto == plain
    results = [r for r in plain if r[0] == "asr_result"]
    # The late w1 keeps turn one's id; w2's interim and final share one.
    late = [r for r in results if r[1] == "w1" and r[2]]
    w2 = [r for r in results if r[1] == "w2"]
    assert late[0][5] == results[0][5]
    assert w2[0][5] == w2[-1][5] != late[0][5]


@pytest.mark.asyncio
async def test_auto_keeps_frames_offered_while_a_timed_out_socket_drains(
    monkeypatch,
):
    from websockets.asyncio.client import ClientConnection

    from speko_asr_python import client as client_module
    from speko_asr_python.continuation import Limits

    monkeypatch.setattr(
        client_module,
        "Limits",
        lambda **kwargs: Limits(**{**kwargs, "write_timeout": 0.2}),
    )
    original = ClientConnection.send
    writes = []

    async def hanging_send(self, message, *args, **kwargs):
        if isinstance(message, bytes):
            writes.append(len(message))
            if len(writes) == 2:
                await asyncio.Event().wait()
        await original(self, message, *args, **kwargs)

    monkeypatch.setattr(ClientConnection, "send", hanging_send)
    fake = FakeRelay(final_every=1, covered=False)
    async with relay(fake) as origin:
        ext, events = extension(origin, continuation="auto")
        ext.RECONNECT_DELAYS = (0.05,)
        await ext.start_connection()
        for value in range(1, 6):
            # Block 2's write hangs; 3-5 come while the socket drains.
            await ext._handle_audio_frame(
                ext.ten_env, session_frame(block(value), "s")
            )
        await wait_until(lambda: len(fake.dials) == 2 and ext.is_connected())
        while not ext.audio_frames_queue.empty():
            held = ext.audio_frames_queue.get_nowait()
            await ext._handle_audio_frame(ext.ten_env, held)
        await asyncio.sleep(0.3)
        await ext.stop_connection()
    words = final_words(events)
    assert {"w3", "w4", "w5"} <= set(words), words
    assert not gap_errors(events)


@pytest.mark.parametrize("continuation", [False, "auto"])
@pytest.mark.asyncio
async def test_an_answer_before_the_commit_write_returns_ends_the_finalize(
    monkeypatch, continuation
):
    from websockets.asyncio.client import ClientConnection

    original = ClientConnection.send

    async def slow_commit(self, message, *args, **kwargs):
        await original(self, message, *args, **kwargs)
        if isinstance(message, str) and "input.commit" in message:
            # On the wire; its answer arrives before the write returns.
            await asyncio.sleep(0.2)

    monkeypatch.setattr(ClientConnection, "send", slow_commit)
    fake = FakeRelay(final_every=1000, covered=False)
    async with relay(fake) as origin:
        ext, events = extension(
            origin, continuation=continuation, finalize_timeout_sec=2.0
        )
        await ext.start_connection()
        await ext.send_audio(frame(block(1)), "s")
        loop = asyncio.get_running_loop()
        started = loop.time()
        await ext.on_data(ext.ten_env, finalize_data("one"))
        elapsed = loop.time() - started
        await ext.stop_connection()
    assert elapsed < 1.0, elapsed
    assert final_words(events) == ["w1"]
    assert [e["finalize_id"] for e in payloads(events, "asr_finalize_end")] == [
        "one"
    ]


@pytest.mark.asyncio
async def test_auto_counts_a_frame_once_when_the_first_covered_ms_comes_mid_write(
    monkeypatch,
):
    from websockets.asyncio.client import ClientConnection

    original = ClientConnection.send

    async def slow_send(self, message, *args, **kwargs):
        await original(self, message, *args, **kwargs)
        if isinstance(message, bytes):
            # On the wire; its final (the first covered_ms) arrives first.
            await asyncio.sleep(0.1)

    monkeypatch.setattr(ClientConnection, "send", slow_send)
    fake = FakeRelay(final_every=1)
    async with relay(fake) as origin:
        ext, _ = extension(origin, continuation="auto")
        await ext.start_connection()
        for value in (1, 2):
            await ext.send_audio(frame(block(value)), "s")
            await asyncio.sleep(0.1)
        sent = ext._sent_audio_bytes
        timeline = ext.audio_timeline.get_total_user_audio_duration()
        await ext.stop_connection()
    assert sent == 2 * BLOCK
    assert timeline == 2 * BLOCK_MS
