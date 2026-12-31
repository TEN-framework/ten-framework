#
# This file is part of TEN Framework, an open source project.
# Licensed under the Apache License, Version 2.0.
# See the LICENSE file for more information.
#
"""What AirCaps receives, and what the rest of the graph receives, in a session.

Every case drives the extension through its TEN boundary (data and audio
frames in, data out) against a local AirCaps service (`mock_server.py`);
nothing reaches the real service.
"""

import asyncio
import json
import os
import tempfile
import time
from collections.abc import Awaitable, Callable
from typing import Any

from ten_runtime import (
    AsyncExtensionTester,
    AsyncTenEnvTester,
    AudioFrame,
    AudioFrameDataFmt,
    Data,
)

from .mock_server import MockAirCaps, available_port

KEY = "fake-key-for-the-local-mock"
DUMP_DIR = tempfile.mkdtemp(prefix="aircaps_dump_")
ADDON = "aircaps_asr_python"
SCENARIO_TIMEOUT_S = 5.0


class Session(AsyncExtensionTester):
    """Runs one scenario and records every data message the extension sends."""

    def __init__(self, scenario, server: MockAirCaps) -> None:
        super().__init__()
        self._scenario = scenario
        self.server = server
        self.env: AsyncTenEnvTester | None = None
        self.received: list[tuple[str, dict[str, Any]]] = []
        self._taken: set[int] = set()
        self._arrived = asyncio.Event()
        self.failure: BaseException | None = None

    async def on_start(self, ten_env_tester: AsyncTenEnvTester) -> None:
        self.env = ten_env_tester
        asyncio.create_task(self._run())

    async def _run(self) -> None:
        assert self.env is not None
        try:
            await asyncio.wait_for(
                self._scenario(self, self.server),
                SCENARIO_TIMEOUT_S,
            )
        except BaseException as e:  # reported by run()
            self.failure = e
        finally:
            self.env.stop_test()

    async def on_data(
        self, ten_env_tester: AsyncTenEnvTester, data: Data
    ) -> None:
        raw, _ = data.get_property_to_json("")
        self.received.append((data.get_name(), json.loads(raw or "{}")))
        self._arrived.set()

    async def send_audio_frame(self, frame: AudioFrame) -> None:
        assert self.env is not None
        await self.env.send_audio_frame(frame)

    async def send_data(self, data: Data) -> None:
        assert self.env is not None
        await self.env.send_data(data)

    def _take(
        self, names: tuple[str, ...]
    ) -> tuple[str, dict[str, Any]] | None:
        for index, (name, payload) in enumerate(self.received):
            if index not in self._taken and name in names:
                self._taken.add(index)
                return name, payload
        return None

    async def expect(
        self,
        *names: str,
        timeout: float,
    ) -> tuple[str, dict[str, Any]]:
        """The oldest unread message with one of these names, in arrival order."""
        deadline = time.monotonic() + timeout
        while (found := self._take(names)) is None:
            remaining = deadline - time.monotonic()
            assert (
                remaining > 0
            ), f"no {names} within {timeout} s: {self.received}"
            self._arrived.clear()
            try:
                await asyncio.wait_for(self._arrived.wait(), remaining)
            except asyncio.TimeoutError:
                pass
        return found

    def unread(self, name: str) -> list[dict[str, Any]]:
        return [
            payload
            for index, (kind, payload) in enumerate(self.received)
            if kind == name and index not in self._taken
        ]


Scenario = Callable[[Session, MockAirCaps], Awaitable[None]]


def props(params: dict[str, Any] | None = None, **top: Any) -> dict[str, Any]:
    return {
        "finalize_timeout_ms": 300,
        "reconnect_delay_ms": 10,
        **top,
        "params": {"api_key": KEY, **(params or {})},
    }


def case(properties: dict[str, Any], fixed_url: bool = False):
    """Turn an async scenario into a test run against a fresh mock service.

    By default the extension looks its address up from the mock; with
    fixed_url it is given the session address and skips the lookup.
    """

    def decorator(scenario: Scenario):
        def test() -> None:
            config = json.loads(json.dumps(properties))
            server = MockAirCaps(available_port())
            key = "url" if fixed_url else "lookup_url"
            config["params"].setdefault(
                key, server.url if fixed_url else server.lookup_url
            )
            server.start()
            try:
                session = Session(scenario, server)
                session.set_test_mode_single(ADDON, json.dumps(config))
                session.run()
            finally:
                server.stop()
            if session.failure is not None:
                raise session.failure

        test.__name__ = scenario.__name__
        test.__doc__ = scenario.__doc__
        return test

    return decorator


def pcm(ms: int, value: int = 1) -> bytes:
    return bytes([value, 0]) * (16 * ms)


async def hear(ctx: Session, data: bytes, session: str | None = None) -> None:
    frame = AudioFrame.create("pcm_frame")
    if session is not None:
        frame.set_property_from_json(
            "metadata", json.dumps({"session_id": session})
        )
    frame.set_sample_rate(16000)
    frame.set_bytes_per_sample(2)
    frame.set_number_of_channels(1)
    frame.set_samples_per_channel(len(data) // 2)
    frame.set_data_fmt(AudioFrameDataFmt.INTERLEAVE)
    frame.alloc_buf(len(data))
    buf = frame.lock_buf()
    buf[:] = data
    frame.unlock_buf(buf)
    await ctx.send_audio_frame(frame)


async def hear_frames(
    ctx: Session, ms: int, value: int = 1, session: str | None = None
) -> bytes:
    """Send `ms` of audio as 10 ms frames; returns the bytes sent."""
    sent = b""
    for _ in range(ms // 10):
        frame = pcm(10, value)
        await hear(ctx, frame, session)
        sent += frame
    return sent


async def send(ctx: Session, name: str, **properties: Any) -> None:
    data = Data.create(name)
    for key, value in properties.items():
        if isinstance(value, dict):
            data.set_property_from_json(key, json.dumps(value))
        else:
            data.set_property_string(key, value)
    await ctx.send_data(data)


async def payload_of(
    ctx: Session, name: str, timeout: float = 0.5
) -> dict[str, Any]:
    return (await ctx.expect(name, timeout=timeout))[1]


async def states(ctx: Session, *expected: str, timeout: float = 0.5) -> None:
    for state in expected:
        change = await payload_of(
            ctx, "connection_status_changed", timeout=timeout
        )
        assert change["current"] == state, change


async def connected(ctx: Session) -> None:
    await states(ctx, "connecting", "connected")


async def finalize(ctx: Session, finalize_id: str, session: str = "s1") -> None:
    await send(
        ctx,
        "asr_finalize",
        finalize_id=finalize_id,
        metadata={"session_id": session},
    )


# ---------- the session request ----------


@case(
    props(
        {
            "keyterms": ["Northstar Dental", "Dr. Ibarra"],
            "smart_format": True,
            "background_suppression": "true",
            "end_of_turn": True,
            "end_of_turn_mode": "Balanced",
            "max_turn_silence_ms": 1200,
            "sample_rate": 8000,
            "encoding": "mulaw",
            "client": "other",
        },
        language="en-GB",
        hotwords=["Siobhan|10", "Northstar Dental"],
    ),
)
async def test_start_pins_the_audio_format_and_carries_the_options(
    ctx: Session,
    aircaps: MockAirCaps,
):
    features = (await payload_of(ctx, "provide_features"))["features"]
    assert features["asr.vendor"] == "aircaps"
    await connected(ctx)

    assert aircaps.starts() == [
        {
            "type": "start",
            "model": "aircaps-live-1",
            "client": "ten-framework",
            "encoding": "pcm_s16le",
            "sample_rate": 16000,
            "channels": 1,
            "transcript_text": "incremental",
            "language": "en",
            "keyterms": ["Siobhan", "Northstar Dental", "Dr. Ibarra"],
            "smart_format": True,
            "background_suppression": True,
            "end_of_turn": True,
            "end_of_turn_mode": "balanced",
            "max_turn_silence_ms": 1200,
        },
    ]
    lookup, upgrade = aircaps.requests[0], aircaps.requests[1]
    assert lookup["query"] == {"model": "aircaps-live-1"}
    for request in (lookup, upgrade):
        assert ("authorization", f"Bearer {KEY}") in request["headers"]


def _language_case(params_language: str | None, top: str, expected: str):
    params: dict[str, Any] = {}
    if params_language is not None:
        params["language"] = params_language

    @case(props(params, language=top))
    async def scenario(ctx: Session, aircaps: MockAirCaps):
        await connected(ctx)
        assert aircaps.starts()[0]["language"] == expected

    return scenario


test_language_auto_is_left_to_the_vendor = _language_case(
    "auto", "fr-FR", "auto"
)
test_params_language_wins_and_is_normalised = _language_case(
    "ES-mx", "fr-FR", "es"
)
test_top_level_language_is_used_alone = _language_case(None, "ja-JP", "ja")
# A deployment-wide default language the model does not support.
test_unusable_top_level_language_means_auto = _language_case(
    None, "it-IT", "auto"
)


def _refused_request_case(params: dict[str, Any]):
    @case(props(params))
    async def scenario(ctx: Session, aircaps: MockAirCaps):
        error = await payload_of(ctx, "error")
        assert error["code"] == -1000
        assert error["vendor_info"]["vendor"] == "aircaps"
        await states(ctx, "connecting", "disconnected")
        await asyncio.sleep(0.05)
        assert aircaps.requests == []
        assert ctx.unread("error") == []

    return scenario


# Each one is a session the vendor refuses every time.
test_unsupported_language_is_refused = _refused_request_case({"language": "it"})
test_smart_format_outside_english_is_refused = _refused_request_case(
    {"language": "es", "smart_format": True}
)
test_unknown_model_is_refused = _refused_request_case({"model": "a5s-async-v1"})
test_out_of_range_turn_setting_is_refused = _refused_request_case(
    {"max_turn_silence_ms": 200}
)
test_unknown_turn_mode_is_refused = _refused_request_case(
    {"end_of_turn_mode": "fast"}
)
test_blank_api_key_is_refused = _refused_request_case({"api_key": " "})
test_a_plain_ws_url_to_another_host_is_refused = _refused_request_case(
    {"url": "ws://aircaps.example/v1/realtime"}
)


# ---------- the address lookup ----------


@case(props())
async def test_every_session_looks_its_address_up_again(
    ctx: Session, aircaps: MockAirCaps
):
    await connected(ctx)
    await aircaps.close(1012, "restarting")
    await states(ctx, "disconnected", "connecting", "connected")
    assert len(aircaps.lookup_requests()) == 2
    assert len(aircaps.starts()) == 2


@case(props())
async def test_a_refused_lookup_is_fatal_and_never_retried(
    ctx: Session, aircaps: MockAirCaps
):
    # No vendor code in the body: the HTTP status alone has to decide.
    aircaps.lookups.append((401, {}))
    error = await payload_of(ctx, "error")
    assert error["code"] == -1000
    assert error["vendor_info"]["code"] == "401"
    await states(ctx, "connecting", "disconnected")
    await asyncio.sleep(0.1)
    assert len(aircaps.lookup_requests()) == 1
    assert aircaps.starts() == []


@case(props())
async def test_a_failing_lookup_falls_back_to_the_last_address(
    ctx: Session, aircaps: MockAirCaps
):
    await connected(ctx)
    aircaps.lookups += [(503, {}), (503, {}), (503, {})]
    await aircaps.close(1012, "restarting")
    await states(ctx, "disconnected", "connecting", "connected")
    assert len(aircaps.lookup_requests()) == 4
    assert len(aircaps.starts()) == 2


@case(props())
async def test_a_looked_up_plain_ws_address_elsewhere_is_not_used(
    ctx: Session, aircaps: MockAirCaps
):
    # That answer would send the key and audio unencrypted to another host;
    # the next lookup is asked instead.
    aircaps.lookups.append((200, {"websocket_url": "ws://aircaps.example/v1"}))
    await connected(ctx)
    assert len(aircaps.lookup_requests()) == 2
    assert len(aircaps.starts()) == 1


# ---------- results ----------


@case(props(language="en-US"))
async def test_each_turn_is_cut_from_the_session_transcript(
    ctx: Session, aircaps: MockAirCaps
):
    await connected(ctx)
    await hear_frames(ctx, 40, session="s1")
    await aircaps.transcript("Hi, I would")
    interim = await payload_of(ctx, "asr_result")
    assert (interim["text"], interim["final"]) == ("Hi, I would", False)
    await aircaps.transcript("want", delete=5)
    assert (await payload_of(ctx, "asr_result"))["text"] == "Hi, I want"
    await aircaps.transcript(" a table", final=True)
    first = await payload_of(ctx, "asr_result")
    assert (first["text"], first["final"]) == ("Hi, I want a table", True)
    assert first["metadata"]["session_id"] == "s1"
    assert first["metadata"]["asr_info"]["vendor"] == "aircaps"
    assert first["language"] == "en-US"
    # The closing mark settled after the final belongs to the turn already sent.
    await aircaps.transcript(".")
    await aircaps.transcript(" For two.", final=True)
    second = await payload_of(ctx, "asr_result")
    assert (second["text"], second["final"]) == ("For two.", True)
    assert ctx.unread("asr_result") == []


@case(props())
async def test_a_final_with_no_new_text_sends_no_result(
    ctx: Session, aircaps: MockAirCaps
):
    await connected(ctx)
    await aircaps.transcript("Yes.", final=True)
    assert (await payload_of(ctx, "asr_result"))["text"] == "Yes."
    await aircaps.transcript("", final=True)
    await aircaps.transcript(" No", final=False)
    assert (await payload_of(ctx, "asr_result"))["text"] == "No"
    assert ctx.unread("asr_result") == []


@case(props({"language": "auto"}))
async def test_auto_language_reports_the_tokens_majority_language(
    ctx: Session, aircaps: MockAirCaps
):
    await connected(ctx)
    await aircaps.transcript(
        "Can you check mi próxima cita?",
        final=True,
        token_languages=[
            ["Can", "en", 1.0],
            [" mi", "es", 1.0],
            [" pró", "es", 1.0],
            ["xima", "es", 0.9],
        ],
    )
    assert (await payload_of(ctx, "asr_result"))["language"] == "es-ES"


@case(props({"end_of_turn": True}))
async def test_a_turn_the_vendor_ends_carries_its_reason(
    ctx: Session, aircaps: MockAirCaps
):
    await connected(ctx)
    await aircaps.transcript(
        "All done.",
        final=True,
        end_of_turn=True,
        reason="model",
        end_of_turn_confidence=0.8,
    )
    info = (await payload_of(ctx, "asr_result"))["metadata"]["asr_info"]
    assert info == {
        "vendor": "aircaps",
        "end_of_turn": True,
        "reason": "model",
        "end_of_turn_confidence": 0.8,
    }


@case(props())
async def test_timestamps_span_the_user_audio_of_each_turn(
    ctx: Session, aircaps: MockAirCaps
):
    await connected(ctx)
    await hear_frames(ctx, 200)
    await aircaps.wait_for(lambda: len(aircaps.audio()) >= 200 * 32)
    await aircaps.transcript("One.", final=True)
    first = await payload_of(ctx, "asr_result")
    assert (first["start_ms"], first["duration_ms"]) == (0, 200)
    await hear_frames(ctx, 100)
    await aircaps.wait_for(lambda: len(aircaps.audio()) >= 300 * 32)
    await aircaps.transcript(" Two.", final=True)
    second = await payload_of(ctx, "asr_result")
    assert (second["start_ms"], second["duration_ms"]) == (200, 100)


# ---------- finalize ----------


@case(props(dump=True, dump_path=DUMP_DIR))
async def test_finalize_goes_after_every_earlier_frame_and_ends_once(
    ctx: Session, aircaps: MockAirCaps
):
    await connected(ctx)
    sent = await hear_frames(ctx, 50, session="s1")
    await finalize(ctx, "f1")
    end = await payload_of(ctx, "asr_finalize_end")
    assert end["finalize_id"] == "f1"
    assert end["metadata"]["session_id"] == "s1"
    numbers = [n for n, _ in aircaps.texts("finalize")]
    assert numbers == [1]
    # Every frame heard before the finalize reached the vendor before it.
    finalize_at = next(
        i
        for i, (_, kind, payload) in enumerate(aircaps.events)
        if kind == "text" and payload.get("type") == "finalize"
    )
    before = b"".join(
        payload
        for _, kind, payload in aircaps.events[:finalize_at]
        if kind == "audio"
    )
    assert before == sent
    await asyncio.sleep(0.05)
    assert ctx.unread("asr_finalize_end") == []


@case(props(finalize_timeout_ms=100))
async def test_a_finalize_without_a_final_ends_on_time(
    ctx: Session, aircaps: MockAirCaps
):
    aircaps.answer_finalize = False
    await connected(ctx)
    started = time.monotonic()
    await finalize(ctx, "f1")
    end = await payload_of(ctx, "asr_finalize_end")
    assert end["finalize_id"] == "f1"
    assert time.monotonic() - started >= 0.09


@case(props())
async def test_overlapping_finalizes_end_in_order_with_their_own_ids(
    ctx: Session, aircaps: MockAirCaps
):
    await connected(ctx)
    await finalize(ctx, "f1", "s1")
    await finalize(ctx, "f2", "s2")
    first = await payload_of(ctx, "asr_finalize_end")
    second = await payload_of(ctx, "asr_finalize_end")
    assert [first["finalize_id"], second["finalize_id"]] == ["f1", "f2"]
    assert [
        first["metadata"]["session_id"],
        second["metadata"]["session_id"],
    ] == [
        "s1",
        "s2",
    ]


@case(props({"end_of_turn": True}, finalize_timeout_ms=2000))
async def test_a_turn_the_vendor_ends_answers_no_finalize(
    ctx: Session, aircaps: MockAirCaps
):
    aircaps.answer_finalize = False
    await connected(ctx)
    await finalize(ctx, "f1")
    await aircaps.wait_for(lambda: len(aircaps.texts("finalize")) == 1)
    await aircaps.transcript(
        "Done.", final=True, end_of_turn=True, reason="model"
    )
    await payload_of(ctx, "asr_result")
    await asyncio.sleep(0.05)
    assert ctx.unread("asr_finalize_end") == []
    await aircaps.transcript("", final=True, end_of_turn=False, reason="manual")
    assert (await payload_of(ctx, "asr_finalize_end"))["finalize_id"] == "f1"


@case(props(finalize_timeout_ms=5000))
async def test_a_vendor_close_ends_a_pending_finalize_once_and_reconnects(
    ctx: Session, aircaps: MockAirCaps
):
    aircaps.answer_finalize = False
    await connected(ctx)
    await finalize(ctx, "f1")
    await aircaps.wait_for(lambda: len(aircaps.texts("finalize")) == 1)
    await aircaps.close(1011, "internal_error")
    assert (await payload_of(ctx, "asr_finalize_end"))["finalize_id"] == "f1"
    await states(ctx, "disconnected", "connecting", "connected")
    await asyncio.sleep(0.05)
    assert ctx.unread("asr_finalize_end") == []


@case(props({"language": "it"}, finalize_timeout_ms=5000))
async def test_a_finalize_after_an_invalid_config_ends_at_once(
    ctx: Session, aircaps: MockAirCaps
):
    await payload_of(ctx, "error")
    await finalize(ctx, "f1")
    assert (await payload_of(ctx, "asr_finalize_end", 0.3))[
        "finalize_id"
    ] == "f1"


# ---------- errors and reconnects ----------


def _start_refused_case(code: str, close_code: int, fatal: bool):
    @case(props())
    async def scenario(ctx: Session, aircaps: MockAirCaps):
        aircaps.start_errors.append((code, close_code))
        error = await payload_of(ctx, "error")
        assert error["code"] == (-1000 if fatal else 1000)
        assert error["vendor_info"] == {
            "vendor": "aircaps",
            "code": code,
            "message": code,
        }
        if fatal:
            await states(ctx, "connecting", "disconnected")
            await asyncio.sleep(0.1)
            assert len(aircaps.starts()) == 1
        else:
            await states(
                ctx, "connecting", "disconnected", "connecting", "connected"
            )

    return scenario


test_an_unauthorized_start_is_fatal = _start_refused_case(
    "unauthorized", 4401, True
)
test_an_exhausted_balance_is_fatal = _start_refused_case(
    "insufficient_balance", 4409, True
)
test_a_busy_account_is_retried = _start_refused_case(
    "quota_unavailable", 4409, False
)
test_a_server_at_capacity_is_retried = _start_refused_case(
    "streaming_unavailable", 1013, False
)


@case(props())
async def test_a_vendor_error_mid_session_is_reported_with_its_code(
    ctx: Session, aircaps: MockAirCaps
):
    await connected(ctx)
    await aircaps.send(
        {
            "type": "error",
            "code": "realtime_rate_exceeded",
            "message": "too fast",
        }
    )
    await aircaps.close(4409, "realtime_rate_exceeded")
    error = await payload_of(ctx, "error")
    assert error["code"] == 1000
    assert error["vendor_info"]["code"] == "realtime_rate_exceeded"
    assert error["vendor_info"]["message"] == "too fast"
    await states(ctx, "disconnected", "connecting", "connected")


@case(props())
async def test_a_normal_close_reconnects_without_an_error(
    ctx: Session, aircaps: MockAirCaps
):
    await connected(ctx)
    await aircaps.send({"type": "session_limit"})
    await aircaps.close(1000, "")
    await states(ctx, "disconnected", "connecting", "connected")
    assert ctx.unread("error") == []


@case(props(reconnect_delay_ms=1))
async def test_retries_go_on_without_a_fatal_error_by_default(
    ctx: Session, aircaps: MockAirCaps
):
    aircaps.start_errors += [("internal_error", 1011)] * 5
    for _ in range(5):
        error = await payload_of(ctx, "error")
        assert error["code"] == 1000
    await aircaps.wait_for(lambda: len(aircaps.starts()) == 6)
    await states(
        ctx, *["connecting", "disconnected"] * 5, "connecting", "connected"
    )
    assert all(e["code"] == 1000 for e in ctx.unread("error"))


@case(props(reconnect_max_attempts=2))
async def test_the_retry_count_restarts_after_each_handshake(
    ctx: Session, aircaps: MockAirCaps
):
    await connected(ctx)
    # Two cycles: without the restart the second would exceed the ceiling.
    for _ in range(2):
        aircaps.start_errors.append(("internal_error", 1011))
        await aircaps.close(1011, "internal_error")
        await aircaps.wait_for(
            lambda n=len(aircaps.starts()): len(aircaps.starts()) >= n + 2
        )
    assert all(e["code"] == 1000 for e in ctx.unread("error"))


@case(props(reconnect_max_attempts=2))
async def test_a_retry_ceiling_ends_in_one_fatal_error(
    ctx: Session, aircaps: MockAirCaps
):
    aircaps.start_errors += [("internal_error", 1011)] * 3
    errors = [await payload_of(ctx, "error") for _ in range(4)]
    assert [e["code"] for e in errors] == [1000, 1000, 1000, -1000]
    await asyncio.sleep(0.1)
    assert len(aircaps.starts()) == 3


@case(props())
async def test_connection_status_reports_vendor_metadata_without_secrets(
    ctx: Session, aircaps: MockAirCaps
):
    await states(ctx, "connecting")
    change = await payload_of(ctx, "connection_status_changed")
    assert change["current"] == "connected"
    vendor = change["metadata"]["vendor_metadata"]
    assert vendor["model"] == "aircaps-live-1"
    assert vendor["url"] == aircaps.url
    assert KEY not in json.dumps(ctx.received)


@case(props())
async def test_metrics_carry_connect_delay_and_the_session(
    ctx: Session, aircaps: MockAirCaps
):
    await connected(ctx)
    metrics = await payload_of(ctx, "metrics")
    assert metrics["metrics"].get("connect_delay", -1) >= 0
    await hear_frames(ctx, 40, session="s1")
    await aircaps.wait_for(lambda: len(aircaps.audio()) >= 40 * 32)
    await aircaps.transcript("Hello")
    await payload_of(ctx, "asr_result")
    ttfw = await payload_of(ctx, "metrics")
    assert "ttfw" in ttfw["metrics"]
    assert ttfw["metadata"]["session_id"] == "s1"


@case(props(reconnect_delay_ms=50))
async def test_audio_from_an_outage_arrives_complete_and_in_order(
    ctx: Session, aircaps: MockAirCaps
):
    await connected(ctx)
    before = await hear_frames(ctx, 40, value=1)
    await aircaps.wait_for(lambda: len(aircaps.audio(1)) == len(before))
    await aircaps.close(1011, "internal_error")
    await states(ctx, "disconnected")
    during = await hear_frames(ctx, 40, value=2)
    await states(ctx, "connecting", "connected")
    after = await hear_frames(ctx, 40, value=3)
    await aircaps.wait_for(
        lambda: len(aircaps.audio(2)) == len(during) + len(after)
    )
    assert aircaps.audio(1) == before
    assert aircaps.audio(2) == during + after


DUMP_ONLY_DIR = os.path.join(DUMP_DIR, "raw")
DUMP_SENT: list[bytes] = []


@case(props(dump=True, dump_path=DUMP_ONLY_DIR))
async def _dump_one_turn(ctx: Session, aircaps: MockAirCaps):
    await connected(ctx)
    DUMP_SENT.append(await hear_frames(ctx, 60, value=5))
    await finalize(ctx, "f1")
    await payload_of(ctx, "asr_finalize_end")
    await aircaps.wait_for(lambda: len(aircaps.audio()) == len(DUMP_SENT[0]))


def test_dump_holds_the_sent_audio_without_protocol_messages() -> None:
    """The dump is written out when the extension stops: read it after the run."""
    _dump_one_turn()
    with open(os.path.join(DUMP_ONLY_DIR, "aircaps_asr_in.pcm"), "rb") as dump:
        assert dump.read() == DUMP_SENT[0]


@case(props(reconnect_delay_ms=50, finalize_timeout_ms=2000))
async def test_outage_audio_reaches_the_vendor_before_a_finalize(
    ctx: Session, aircaps: MockAirCaps
):
    # No live audio follows the outage, so nothing else would flush it.
    await connected(ctx)
    await aircaps.close(1011, "internal_error")
    await states(ctx, "disconnected")
    during = await hear_frames(ctx, 40, value=2)
    await states(ctx, "connecting", "connected")
    await finalize(ctx, "f1")
    await payload_of(ctx, "asr_finalize_end")
    on_second = [(k, p) for n, k, p in aircaps.events if n == 2]
    at = next(
        i
        for i, (k, p) in enumerate(on_second)
        if k == "text" and p.get("type") == "finalize"
    )
    assert b"".join(p for k, p in on_second[:at] if k == "audio") == during


@case(props(language="en-US"))
async def test_one_session_takes_two_audio_and_finalize_cycles(
    ctx: Session, aircaps: MockAirCaps
):
    await connected(ctx)
    for turn, (finalize_id, text) in enumerate(
        [("f1", "First turn."), ("f2", "Second turn.")]
    ):
        await hear_frames(ctx, 100, session="s1")
        await aircaps.wait_for(
            lambda n=turn: len(aircaps.audio()) >= (n + 1) * 100 * 32
        )
        aircaps.finalize_replies.append(
            [
                {
                    "type": "transcript",
                    "text_delete": 0,
                    "text_append": f" {text}" if turn else text,
                    "is_final": True,
                }
            ]
        )
        aircaps.answer_finalize = False
        await finalize(ctx, finalize_id)
        result = await payload_of(ctx, "asr_result")
        assert (result["text"], result["final"]) == (text, True)
        assert result["start_ms"] == turn * 100
        end = await payload_of(ctx, "asr_finalize_end")
        assert end["finalize_id"] == finalize_id
    assert len(aircaps.starts()) == 1
    assert ctx.unread("asr_finalize_end") == []


@case(props(reconnect_delay_ms=50))
async def test_a_turn_heard_only_during_an_outage_carries_its_session(
    ctx: Session, aircaps: MockAirCaps
):
    # Every frame of the turn waits in the buffer; no live frame follows.
    await connected(ctx)
    await aircaps.close(1011, "internal_error")
    await states(ctx, "disconnected")
    await hear_frames(ctx, 40, session="s9")
    await states(ctx, "connecting", "connected")
    await aircaps.wait_for(lambda: len(aircaps.audio(2)) == 40 * 32)
    await aircaps.transcript("Buffered.", final=True)
    result = await payload_of(ctx, "asr_result")
    assert result["metadata"]["session_id"] == "s9"


@case(props(finalize_timeout_ms=100))
async def test_a_late_reply_to_a_timed_out_finalize_ends_no_other(
    ctx: Session, aircaps: MockAirCaps
):
    aircaps.answer_finalize = False
    await connected(ctx)
    await finalize(ctx, "f1")
    assert (await payload_of(ctx, "asr_finalize_end"))["finalize_id"] == "f1"
    await finalize(ctx, "f2")
    await aircaps.wait_for(lambda: len(aircaps.texts("finalize")) == 2)
    # f1's answer, late: it must not end f2. The interim after it arrives
    # once the late final has been handled, so f2 is still open then.
    await aircaps.transcript("", final=True)
    await aircaps.transcript("Still talking")
    await payload_of(ctx, "asr_result")
    assert ctx.unread("asr_finalize_end") == []
    # f2's answer.
    await aircaps.transcript("", final=True)
    assert (await payload_of(ctx, "asr_finalize_end"))["finalize_id"] == "f2"


@case(props(language="en-US", finalize_timeout_ms=2000))
async def test_overlapping_finalizes_each_end_their_turn_at_their_own_cut(
    ctx: Session, aircaps: MockAirCaps
):
    aircaps.answer_finalize = False
    await connected(ctx)
    await hear_frames(ctx, 100)
    await finalize(ctx, "f1")
    await hear_frames(ctx, 200)
    await finalize(ctx, "f2")
    await aircaps.wait_for(lambda: len(aircaps.texts("finalize")) == 2)
    await aircaps.transcript("One.", final=True)
    first = await payload_of(ctx, "asr_result")
    assert (first["start_ms"], first["duration_ms"]) == (0, 100)
    await aircaps.transcript(" Two.", final=True)
    second = await payload_of(ctx, "asr_result")
    assert (second["start_ms"], second["duration_ms"]) == (100, 200)
