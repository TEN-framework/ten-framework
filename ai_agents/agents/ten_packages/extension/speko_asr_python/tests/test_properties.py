"""Property tests: random schedules against a fake relay, through the real
extension, client, vendored continuation module and ledger.

Each schedule streams audio in 100 ms blocks, each one word (w<n>, n counting
up from 1, so block n sits at (n - 1) * 100 ms on TEN's audio timeline), and
mixes in relay drops, refused dials, failed and slow writes, commits the relay
never answers, finalizes, TEN session changes and pauses. It ends by clearing
every fault, finalizing, and stopping. Then:

- every word is emitted as a final at most once, in order, at its block's
  place with a 100 ms duration, and under the TEN session its block had;
- every word not emitted lies in a session_gap span or in audio TEN itself
  dropped from its disconnected buffer; the gap of a stream that ended never
  covers an emitted word (a seam gap may: its words "may be missing or
  repeated");
- final results never start before an earlier final; durations are >= 0;
- actual_send never decreases and never exceeds the audio written;
- every finalize ends with asr_finalize_end;
- the reconnect count never passes max_reconnect_attempts: within a TEN
  session no more than one connect plus that many reconnects are refused in
  a row, and a spent budget latches exactly one fatal retry_exhausted;
- nothing is emitted or dialled once stop has begun;
- no Router string (the relay puts a marker in error messages and the route)
  reaches a log line or an emitted message unredacted.
"""

import asyncio
import json
import os
import re
import struct
from dataclasses import dataclass, field
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
from ten_ai_base.message import ModuleErrorCode
from ten_runtime import Data
from websockets.asyncio.server import serve
from websockets.exceptions import ConnectionClosed

from speko_asr_python import client as client_module
from speko_asr_python.config import SpekoASRConfig
from speko_asr_python.continuation import Limits
from speko_asr_python.continuation_compat import ClientWebSocketResponse
from speko_asr_python.extension import SpekoASRExtension

BLOCK = 3_200  # 100 ms of 16 kHz mono PCM
BLOCK_MS = 100
MARK = "SECRETMARK"
MAX_ATTEMPTS = 4
# A short replay log, so outages overflow it (audio goes in faster than
# realtime here).
LOG_CAP_MS = 1_000
EXAMPLES = int(os.environ.get("SPEKO_PROPERTY_EXAMPLES", "40"))


def block(value: int) -> bytes:
    return struct.pack("<h", value) * (BLOCK // 2)


@dataclass
class Faults:
    """What the schedule asks of the relay and the client's socket."""

    drop_next: bool = False
    drop_with_error: bool = False
    refuse_dials: int = 0
    ignore_commit: bool = False
    fail_writes: int = 0
    slow_writes: int = 0
    slow_delay: float = 0.0

    def clear(self) -> None:
        self.drop_next = self.drop_with_error = self.ignore_commit = False
        self.refuse_dials = self.fail_writes = self.slow_writes = 0


@dataclass
class Relay:
    faults: Faults
    # Per dial: "refused", "unknown" (key already started) or "ready".
    dials: list[str] = field(default_factory=list)
    # The TEN session of the latest frame when each dial came.
    dial_sessions: list[int] = field(default_factory=list)
    session_index: int = 0
    started: set[str] = field(default_factory=set)
    connections: int = 0
    stopping: bool = False
    dials_after_stop: int = 0

    async def handle(self, connection) -> None:
        key = connection.request.headers.get("Idempotency-Key", "")
        try:
            configure = json.loads(await connection.recv())
        except (ConnectionClosed, ValueError):
            return
        if self.stopping:
            # A configure after stop began: a new session was asked for.
            self.dials_after_stop += 1
        self.dial_sessions.append(self.session_index)
        if key in self.started:
            self.dials.append("unknown")
            await self._send(
                connection,
                {
                    "type": "error",
                    "error": {
                        "code": "request_already_started",
                        "retryable": False,
                    },
                },
            )
            await connection.close()
            return
        if self.faults.refuse_dials > 0:
            self.faults.refuse_dials -= 1
            self.dials.append("refused")
            await self._send(
                connection,
                {
                    "type": "error",
                    "error": {
                        "code": "provider_unavailable",
                        "message": f"{MARK} upstream said no",
                        "retryable": True,
                        "request_id": f"req {MARK}",
                    },
                },
            )
            await connection.close()
            return
        self.started.add(key)
        self.dials.append("ready")
        index = self.connections
        self.connections += 1
        continuation = configure.get("continuation")
        confirmed = isinstance(continuation, dict)
        offset = continuation.get("audio_offset_ms", 0) if confirmed else 0
        await self._send(
            connection,
            {
                "type": "session.ready",
                "request_id": f"req_{index}",
                "commit_ids": True,
                "continuation": confirmed,
                "route": {
                    "provider": "fixture",
                    "model": "fixture-model",
                    "region": "r1",
                    "attempt_id": f"{MARK}-attempt",
                },
            },
        )
        await self._session(connection, offset)

    @staticmethod
    async def _send(connection, value: dict[str, Any]) -> None:
        try:
            await connection.send(json.dumps(value))
        except ConnectionClosed:
            pass

    async def _session(self, connection, offset: int) -> None:
        received, buffer, pending = 0, b"", []

        async def final(commit_id: str | None = None) -> None:
            nonlocal pending
            payload: dict[str, Any] = {
                "type": "transcript.final",
                "text": " ".join(word for word, _ in pending),
                "covered_ms": offset + received // BLOCK * BLOCK_MS,
            }
            if pending:
                payload["segments"] = [
                    {"text": word, "start_ms": start, "end_ms": start + 100}
                    for word, start in pending
                ]
            if commit_id is not None:
                payload["commit_id"] = commit_id
            pending = []
            await self._send(connection, payload)

        try:
            async for message in connection:
                if isinstance(message, bytes):
                    if self.faults.drop_next:
                        self.faults.drop_next = False
                        if self.faults.drop_with_error:
                            await self._send(
                                connection,
                                {
                                    "type": "error",
                                    "error": {
                                        "code": "provider_unavailable",
                                        "message": f"{MARK} provider fell",
                                        "retryable": True,
                                    },
                                },
                            )
                        connection.transport.abort()
                        return
                    buffer += message
                    received += len(message)
                    while len(buffer) >= BLOCK:
                        value = struct.unpack("<h", buffer[:2])[0]
                        start = offset + (received - len(buffer)) // BLOCK * 100
                        buffer = buffer[BLOCK:]
                        pending.append((f"w{value}", start))
                        await self._send(
                            connection,
                            {"type": "transcript.delta", "text": f"w{value}"},
                        )
                        if len(pending) >= 3:
                            await final()
                    continue
                control = json.loads(message)
                if control["type"] == "input.commit":
                    if self.faults.ignore_commit:
                        self.faults.ignore_commit = False
                        continue
                    await final(control.get("commit_id"))
                elif control["type"] == "session.close":
                    if pending:
                        await final()
                    await self._send(
                        connection,
                        {
                            "type": "session.closed",
                            "usage": {"duration_ms": received // 32},
                        },
                    )
                    await connection.close()
                    return
        except ConnectionClosed:
            return


# A fault or control, then that many blocks of audio.
Step = tuple[tuple[str, Any], int]

steps = st.one_of(
    st.tuples(st.just("audio"), st.integers(1, 5)),
    st.tuples(st.just("drop"), st.booleans()),
    st.tuples(st.just("refuse"), st.integers(1, MAX_ATTEMPTS + 1)),
    st.tuples(st.just("fail_write"), st.integers(1, 2)),
    st.tuples(st.just("slow"), st.floats(0.01, 0.12)),
    st.tuples(st.just("ignore_commit"), st.none()),
    st.tuples(st.just("finalize"), st.none()),
    st.tuples(st.just("session"), st.none()),
    st.tuples(st.just("pause"), st.floats(0.0, 0.3)),
)


def _metadata_frame(audio: bytes, session: str):
    frame = MagicMock()
    frame.get_buf.return_value = audio
    frame.lock_buf.return_value = audio
    frame.get_property_to_json.return_value = (
        json.dumps({"session_id": session}),
        None,
    )
    return frame


def _finalize(index: int, session: str):
    data = Data.create("asr_finalize")
    data.set_property_string("finalize_id", f"f{index}")
    data.set_property_from_json("metadata", json.dumps({"session_id": session}))
    return data


GAP = re.compile(r"in (\d+)-(\d+) ms of user audio")
# A stream that ended before its words were final; the other kind is a seam
# the vendored module could not prove, whose words may also be repeated.
ENDED = "stream ended before they were final"


async def run_schedule(schedule: list[Step], stop_early: bool = False) -> None:
    faults = Faults()
    relay = Relay(faults)
    original_send = ClientWebSocketResponse._send

    async def faulty_send(self, data):
        if faults.fail_writes > 0:
            faults.fail_writes -= 1
            transport = getattr(self._connection, "transport", None)
            if transport is not None:
                transport.abort()
            raise ConnectionResetError("write failed")
        await original_send(self, data)
        if faults.slow_writes > 0:
            faults.slow_writes -= 1
            await asyncio.sleep(faults.slow_delay)

    patch = pytest.MonkeyPatch()
    patch.setattr(ClientWebSocketResponse, "_send", faulty_send)
    # Replays at 50x realtime keep an example short; the rules are the same.
    patch.setattr(
        client_module,
        "Limits",
        lambda **kwargs: Limits(
            **{**kwargs, "replay_speed": 50.0, "log_cap_ms": LOG_CAP_MS}
        ),
    )
    try:
        async with serve(relay.handle, "127.0.0.1", 0) as server:
            port = next(iter(server.sockets)).getsockname()[1]
            await _drive(
                relay,
                faults,
                f"http://127.0.0.1:{port}",
                schedule,
                stop_early,
            )
    finally:
        patch.undo()


async def _drive(relay, faults, origin, schedule, stop_early) -> None:
    ext = SpekoASRExtension("speko")
    ext.config = SpekoASRConfig(
        api_key="sk_test_secret_key_long",
        base_url=origin,
        params={
            "finalize_timeout_sec": 0.4,
            "ready_timeout_sec": 2.0,
            "max_reconnect_attempts": MAX_ATTEMPTS,
            # Continuation mechanics from the first byte, covered_ms or not.
            "continuation": True,
        },
    )
    ext.config.update_params()
    ext.RECONNECT_DELAYS = (0.01,)
    ext.ten_env = MagicMock()
    events: list[tuple[str, dict[str, Any]]] = []

    async def send(data):
        raw, _ = data.get_property_to_json("")
        events.append((data.get_name(), json.loads(raw)))

    ext.ten_env.send_data = AsyncMock(side_effect=send)
    # Values of the frames TEN dropped from its disconnected buffer.
    buffer_dropped: set[int] = set()
    drop_frames = ext._record_dropped_frames

    def record_dropped_frames(frames):
        for frame in frames:
            buffer_dropped.add(struct.unpack("<h", frame.get_buf()[:2])[0])
        drop_frames(frames)

    ext._record_dropped_frames = record_dropped_frames
    consumer = asyncio.create_task(ext._audio_frame_consumer())
    ext._connection_requested = True
    await ext.start_connection()

    value, session_index, finalizes = 0, 0, 0
    session_of: dict[int, str] = {}
    sent_samples: list[int] = []

    def sample() -> None:
        assert ext._reconnect_attempts <= MAX_ATTEMPTS
        timeline = ext.audio_timeline
        sent_samples.append(
            timeline.total_user_audio_duration
            + timeline.total_silence_audio_duration
        )

    async def finalize() -> None:
        nonlocal finalizes
        finalizes += 1
        await ext.on_data(
            ext.ten_env, _finalize(finalizes, f"s{session_index}")
        )

    for (kind, arg), blocks in schedule:
        if kind == "audio":
            for _ in range(arg):
                value += 1
                session_of[value] = f"s{session_index}"
                await ext.on_audio_frame(
                    ext.ten_env,
                    _metadata_frame(block(value), f"s{session_index}"),
                )
                await asyncio.sleep(0.01)
        elif kind == "drop":
            faults.drop_next, faults.drop_with_error = True, arg
        elif kind == "refuse":
            faults.refuse_dials = arg
        elif kind == "fail_write":
            faults.fail_writes = arg
        elif kind == "slow":
            faults.slow_writes, faults.slow_delay = 5, arg
        elif kind == "ignore_commit":
            faults.ignore_commit = True
            await finalize()
        elif kind == "finalize":
            await finalize()
        elif kind == "session":
            session_index += 1
            relay.session_index = session_index
        elif kind == "pause":
            await asyncio.sleep(arg)
        for _ in range(blocks):
            value += 1
            session_of[value] = f"s{session_index}"
            await ext.on_audio_frame(
                ext.ten_env,
                _metadata_frame(block(value), f"s{session_index}"),
            )
            await asyncio.sleep(0.01)
        sample()

    # The end: no more faults, and one more block, so the last finalize
    # commits it and the relay finalizes everything before it too (an
    # ignored commit leaves its words with the relay until the next one).
    if not stop_early:
        faults.clear()
        await asyncio.sleep(0.3)
        value += 1
        session_of[value] = f"s{session_index}"
        await ext.on_audio_frame(
            ext.ten_env, _metadata_frame(block(value), f"s{session_index}")
        )
        await finalize()

    def emitted() -> list[dict[str, Any]]:
        return [
            payload
            for name, payload in events
            if name == "asr_result" and payload["final"]
        ]

    def gaps(ended_only: bool = False) -> list[tuple[int, int]]:
        spans = []
        for name, payload in events:
            if (
                name == "error"
                and payload.get("vendor_info", {}).get("code") == "session_gap"
                and (ENDED in payload["message"] or not ended_only)
            ):
                match = GAP.search(payload["message"])
                assert match, payload["message"]
                spans.append((int(match.group(1)), int(match.group(2))))
        return spans

    def in_gap(number: int, ended_only: bool = False) -> bool:
        low, high = (number - 1) * BLOCK_MS, number * BLOCK_MS
        return any(
            start <= low and high <= end for start, end in gaps(ended_only)
        )

    def resolved() -> bool:
        words = {
            int(word["word"][1:])
            for result in emitted()
            for word in result["words"]
        }
        return all(
            n in words or in_gap(n) or n in buffer_dropped
            for n in range(1, value + 1)
        )

    for _ in range(0 if stop_early else 100):
        if resolved() or ext._permanent_error is not None:
            break
        await asyncio.sleep(0.05)
    sample()

    latched = ext._permanent_error is not None
    # Stop: from here nothing is emitted or dialled.
    relay.stopping = True
    before_stop = len(events)
    await ext.on_stop(ext.ten_env)
    after_stop = len(events)
    dials_at_stop = len(relay.dials)
    await asyncio.sleep(0.3)
    consumer.cancel()
    await asyncio.gather(consumer, return_exceptions=True)

    # Nothing after stop.
    assert len(events) == after_stop
    assert len(relay.dials) == dials_at_stop and relay.dials_after_stop == 0
    late = [name for name, _ in events[before_stop:]]
    assert "asr_result" not in late and "error" not in late, late

    # Every word at most once, in order, at its place, under its session.
    for result in emitted():
        # A final's text is its timed words: none goes out untimed.
        assert result["text"].split() == [
            w["word"] for w in result["words"]
        ], result
    words = [
        (int(word["word"][1:]), word, result)
        for result in emitted()
        for word in result["words"]
    ]
    # No interim repeats a word already final.
    final_so_far: set[str] = set()
    for name, payload in events:
        if name != "asr_result":
            continue
        if payload["final"]:
            final_so_far.update(payload["text"].split())
        else:
            assert not final_so_far & set(payload["text"].split()), payload
    numbers = [number for number, _, _ in words]
    assert numbers == sorted(set(numbers)), numbers
    for number, word, result in words:
        assert word["start_ms"] == (number - 1) * BLOCK_MS, (number, word)
        assert word["duration_ms"] == BLOCK_MS, (number, word)
        assert result["metadata"]["session_id"] == session_of[number]
    starts = [result["start_ms"] for result in emitted()]
    assert starts == sorted(starts), starts
    assert all(
        result["duration_ms"] >= 0
        for name, result in events
        if name == "asr_result"
    )

    # Lost words are reported, and only lost words.
    lost = set(range(1, value + 1)) - set(numbers)
    if not stop_early and not latched:
        # A stop ends the stream without reporting what it held.
        assert all(in_gap(n) or n in buffer_dropped for n in lost), (
            sorted(lost),
            gaps(),
            sorted(buffer_dropped),
        )
    # A stream that ended reports only words it really missed.
    assert not [n for n in numbers if in_gap(n, ended_only=True)], (
        numbers,
        gaps(),
    )

    # actual_send: monotone, within what was written.
    assert sent_samples == sorted(sent_samples), sent_samples
    assert sent_samples[-1] <= value * BLOCK_MS
    timeline = ext.audio_timeline
    assert (
        timeline.total_user_audio_duration
        + timeline.total_dropped_audio_duration
        <= value * BLOCK_MS
    )

    # Every finalize ends.
    ends = [name for name, _ in events if name == "asr_finalize_end"]
    assert len(ends) == finalizes

    # The reconnect budget holds. Spent, it latches one fatal
    # retry_exhausted, and the stream is over.
    # A new TEN session has its own budget.
    run = longest = 0
    previous = 0
    for outcome, dial_session in zip(relay.dials, relay.dial_sessions):
        if dial_session != previous:
            run, previous = 0, dial_session
        run = run + 1 if outcome == "refused" else 0
        longest = max(longest, run)
    # A session's first connect is no reconnect: then at most M more.
    assert longest <= MAX_ATTEMPTS + 1
    if latched:
        assert ext._permanent_error.code == "retry_exhausted"
        fatal = [
            payload
            for name, payload in events
            if name == "error"
            and payload["code"] == int(ModuleErrorCode.FATAL_ERROR.value)
        ]
        assert len(fatal) == 1, fatal

    # No Router string unredacted.
    logged = [
        str(call)
        for method in (
            ext.ten_env.log_info,
            ext.ten_env.log_warn,
            ext.ten_env.log_error,
            ext.ten_env.log_debug,
        )
        for call in method.call_args_list
    ]
    assert not [line for line in logged if MARK in line]
    assert MARK not in json.dumps(events)
    if os.environ.get("SPEKO_PROPERTY_VERBOSE"):
        print(
            f"blocks={value} emitted={len(numbers)} gaps={gaps()} "
            f"buffer_dropped={len(buffer_dropped)} dials={relay.dials} "
            f"finalizes={finalizes} stop_early={stop_early}"
        )


@settings(
    max_examples=EXAMPLES,
    deadline=None,
    database=None,
    suppress_health_check=[HealthCheck.too_slow],
)
@given(
    st.lists(st.tuples(steps, st.integers(0, 5)), min_size=3, max_size=12),
    st.booleans(),
)
def test_random_schedules_keep_the_stream_invariants(schedule, stop_early):
    asyncio.run(asyncio.wait_for(run_schedule(schedule, stop_early), 60))
