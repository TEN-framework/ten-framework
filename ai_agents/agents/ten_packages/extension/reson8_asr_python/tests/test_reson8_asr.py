#
# This file is part of TEN Framework, an open source project.
# Licensed under the Apache License, Version 2.0.
# See the LICENSE file for more information.
#
"""What Reson8 receives, and what the rest of the graph receives, in a session.

Every case drives the extension through its TEN boundary (data and audio
frames in, data out) against a local Reson8 endpoint (`mock_server.py`);
nothing reaches the real service.
"""

import asyncio
import json
import os
import tempfile
import time
from collections.abc import Awaitable, Callable
from typing import Any
from urllib.parse import quote

from ten_runtime import (
    AsyncExtensionTester,
    AsyncTenEnvTester,
    AudioFrame,
    AudioFrameDataFmt,
    Data,
)

from .mock_server import MockReson8, available_port

KEY = "r8-test-key-0123456789abcdef"
DUMP_DIR = tempfile.mkdtemp(prefix="reson8_dump_")
ADDON = "reson8_asr_python"
SCENARIO_TIMEOUT_S = 5.0


class Session(AsyncExtensionTester):
    """Runs one scenario and records every data message the extension sends."""

    def __init__(self, scenario, server: MockReson8) -> None:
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

    async def assert_no_data(self, name: str, timeout: float) -> None:
        await asyncio.sleep(timeout)
        unread = [
            payload
            for index, (kind, payload) in enumerate(self.received)
            if kind == name and index not in self._taken
        ]
        assert not unread, unread


Scenario = Callable[[Session, MockReson8], Awaitable[None]]


def props(params: dict[str, Any] | None = None, **top: Any) -> dict[str, Any]:
    return {
        "finalize_timeout_ms": 300,
        "reconnect_delay_ms": 10,
        **top,
        "params": {"api_key": KEY, **(params or {})},
    }


def case(properties: dict[str, Any], url_query: str = ""):
    """Turn an async scenario into a test run against a fresh mock endpoint."""

    def decorator(scenario: Scenario):
        def test() -> None:
            with_url = json.loads(json.dumps(properties))
            server = MockReson8(available_port())
            url = f"{server.url}?{url_query}" if url_query else server.url
            with_url["params"].setdefault("url", url)
            server.start()
            try:
                session = Session(scenario, server)
                session.set_test_mode_single(ADDON, json.dumps(with_url))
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


async def receive(
    ctx: Session,
    *names: str,
    timeout: float = 0.5,
) -> tuple[str, dict[str, Any]]:
    return await ctx.expect(*names, timeout=timeout)


async def payload_of(
    ctx: Session, name: str, timeout: float = 0.5
) -> dict[str, Any]:
    return (await receive(ctx, name, timeout=timeout))[1]


async def states(ctx: Session, *expected: str, timeout: float = 0.5) -> None:
    for state in expected:
        change = await payload_of(
            ctx, "connection_status_changed", timeout=timeout
        )
        assert change["current"] == state, change


async def connected(ctx: Session) -> None:
    await states(ctx, "connecting", "connected")


# ---------- the session request ----------


@case(
    props(
        {
            "phrases": "Kristoff, Reykjavik",
            "sample_rate": 8000,
            "encoding": "mulaw",
            "include_interim": False,
            "diarize": True,
            "foo": "bar",
            "headers": {"X-Org": "7", "authorization": "Bearer other"},
        },
        language="en-US",
        hotwords=["Siobhan|10", "Kristoff"],
    ),
)
async def test_request_pins_the_audio_format_and_carries_language_and_vocabulary(
    ctx: Session,
    reson8: MockReson8,
):
    features = (await payload_of(ctx, "provide_features"))["features"]
    assert features["asr.vendor"] == "reson8"
    assert features["asr.model"] == "rumble-2"
    await connected(ctx)

    assert reson8.query() == {
        "model": "rumble-2",
        "encoding": "pcm_s16le",
        "sample_rate": "16000",
        "channels": "1",
        "include_interim": "true",
        "include_timestamps": "true",
        "include_language": "true",
        "language": "en",
        "phrases": "Siobhan,Kristoff,Reykjavik",
        "foo": "bar",
    }
    headers = reson8.requests[0]["headers"]
    # Custom headers reach the vendor; the protocol's Authorization wins.
    assert [v for k, v in headers if k == "authorization"] == [f"ApiKey {KEY}"]
    assert ("x-org", "7") in headers


def _language_case(
    params_language: str | None,
    top_language: str,
    expected: str | None,
    model: str = "rumble-2",
):
    params: dict[str, Any] = {"model": model}
    if params_language is not None:
        params["language"] = params_language

    @case(props(params, language=top_language))
    async def scenario(ctx: Session, reson8: MockReson8):
        await connected(ctx)
        assert reson8.query().get("language") == expected

    return scenario


test_language_auto_is_left_to_the_vendor = _language_case("auto", "fr-FR", None)
test_language_list_is_normalised_and_params_win = _language_case(
    "nl, EN-gb", "fr-FR", "nl,en"
)
test_language_alias_is_mapped = _language_case("zh-TW", "", "yue")
test_explicit_empty_params_language_is_auto_detect = _language_case(
    "", "fr-FR", None
)
# A deployment-wide default language that resonant-1 does not support.
test_unusable_top_level_language_means_auto = _language_case(
    None, "zh-CN", None, "resonant-1"
)


def _refused_request_case(params: dict[str, Any]):
    @case(props(params))
    async def scenario(ctx: Session, reson8: MockReson8):
        error = await payload_of(ctx, "error")
        assert error["code"] == -1000
        assert error["vendor_info"]["vendor"] == "reson8"
        await states(ctx, "connecting", "disconnected")
        assert reson8.requests == []

    return scenario


# Each one is a request the vendor refuses, or accepts and then closes, every time.
test_bias_above_one_is_refused = _refused_request_case({"bias_strength": 1.5})
test_unsupported_language_is_refused = _refused_request_case(
    {"language": "ja", "model": "resonant-1"}
)
test_patterns_with_phrases_are_refused = _refused_request_case(
    {"model": "resonant-1", "patterns": "[0-9]{6}", "phrases": ["Acme"]},
)
test_blank_api_key_is_refused = _refused_request_case({"api_key": " "})
test_malformed_url_is_refused = _refused_request_case(
    {"url": "wss://127.0.0.1:notaport/v1"}
)
test_a_plain_ws_url_to_another_host_is_refused = _refused_request_case(
    {"url": "ws://reson8.example/v1/speech-to-text/realtime"}
)


@case(props(auto_connect=False))
async def test_a_redirect_is_never_followed(ctx: Session, reson8: MockReson8):
    """Following it would take the proxy headers and the audio elsewhere."""
    reson8.rejections = [(302, "moved")]
    await send(ctx, "trigger_connect")
    error = await payload_of(ctx, "error")
    assert error["code"] == -1000
    assert error["vendor_info"]["code"] == "302"
    await states(ctx, "connecting", "disconnected")
    assert len(reson8.requests) == 1


# ---------- results ----------


@case(props())
async def test_interims_replace_and_only_vendor_finals_are_final(
    ctx: Session,
    reson8: MockReson8,
):
    await connected(ctx)
    await hear_frames(ctx, 200)
    await reson8.wait_for(lambda: len(reson8.audio()) == len(pcm(200)))

    await reson8.send(
        {
            "type": "transcript",
            "text": "Bonjour.",
            "is_final": False,
            "language": "",
        },
        {
            "type": "transcript",
            "text": "Bonjour tout le monde",
            "is_final": True,
            "language": "fr",
            "start_ms": 100,
            "duration_ms": 80,
        },
        {"type": "transcript", "text": "  ", "is_final": False, "language": ""},
        {
            "type": "transcript",
            "text": "Encore",
            "is_final": False,
            "language": "",
        },
    )

    results = [await payload_of(ctx, "asr_result") for _ in range(3)]
    assert [(r["text"], r["final"], r["language"]) for r in results] == [
        ("Bonjour.", False, ""),
        ("Bonjour tout le monde", True, "fr-FR"),
        ("Encore", False, "fr-FR"),
    ]
    assert (results[1]["start_ms"], results[1]["duration_ms"]) == (100, 80)


# ---------- finalize ----------


@case(props(dump=True, dump_path=DUMP_DIR))
async def test_finalize_flushes_after_every_earlier_frame_and_ends_once(
    ctx: Session,
    reson8: MockReson8,
):
    await connected(ctx)
    reson8.replies = [
        [{"type": "transcript", "text": "Done", "is_final": True}]
    ]
    sent = await hear_frames(ctx, 250)
    await send(ctx, "asr_finalize", finalize_id="f1")

    name, result = await receive(ctx, "asr_result", "asr_finalize_end")
    assert (name, result["text"], result["final"]) == (
        "asr_result",
        "Done",
        True,
    )
    name, end = await receive(ctx, "asr_result", "asr_finalize_end")
    assert (name, end["finalize_id"]) == ("asr_finalize_end", "f1")

    events = reson8.events
    flush_at = next(
        i for i, (_, kind, _) in enumerate(events) if kind == "text"
    )
    before = b"".join(p for _, kind, p in events[:flush_at] if kind == "audio")
    assert before == sent
    await ctx.assert_no_data("asr_finalize_end", timeout=0.05)


@case(props(finalize_timeout_ms=100))
async def test_finalize_without_confirmation_ends_on_time_and_promotes_nothing(
    ctx: Session,
    reson8: MockReson8,
):
    await connected(ctx)
    reson8.confirm_flushes = False
    reson8.replies = [
        [{"type": "transcript", "text": "Half a", "is_final": False}]
    ]
    await hear_frames(ctx, 50)
    await send(ctx, "asr_finalize", finalize_id="late")

    interim = await payload_of(ctx, "asr_result")
    assert interim["final"] is False
    end = await payload_of(ctx, "asr_finalize_end")
    assert end["finalize_id"] == "late"
    await ctx.assert_no_data("asr_result", timeout=0.05)


@case(props(finalize_timeout_ms=400))
async def test_a_confirmation_for_nothing_pending_is_ignored(
    ctx: Session,
    reson8: MockReson8,
):
    await connected(ctx)
    reson8.confirm_flushes = False
    reson8.replies = [[{"type": "flush_confirmation", "id": "stale"}]]
    await hear_frames(ctx, 50)
    await send(ctx, "asr_finalize", finalize_id="f1")
    await reson8.wait_for(lambda: reson8.flushes())

    await ctx.assert_no_data("asr_finalize_end", timeout=0.1)
    await reson8.send(
        {"type": "flush_confirmation", "id": reson8.flushes()[0][1]}
    )
    end = await payload_of(ctx, "asr_finalize_end", timeout=0.2)
    assert end["finalize_id"] == "f1"


@case(props())
async def test_overlapping_finalizes_end_in_order_with_their_own_ids(
    ctx: Session,
    reson8: MockReson8,
):
    await connected(ctx)
    await hear_frames(ctx, 50)
    await send(ctx, "asr_finalize", finalize_id="a")
    await hear_frames(ctx, 50)
    await send(ctx, "asr_finalize", finalize_id="b")

    ends = [
        (await payload_of(ctx, "asr_finalize_end"))["finalize_id"]
        for _ in range(2)
    ]
    assert ends == ["a", "b"]
    assert len(reson8.flushes()) == 2
    await ctx.assert_no_data("asr_finalize_end", timeout=0.05)


# ---------- errors and recovery ----------


@case(props(finalize_timeout_ms=5000))
async def test_vendor_close_ends_pending_finalize_once_and_reconnects(
    ctx: Session,
    reson8: MockReson8,
):
    await connected(ctx)
    reson8.confirm_flushes = False
    await hear_frames(ctx, 100)
    await send(ctx, "asr_finalize", finalize_id="f1")
    await reson8.wait_for(lambda: reson8.flushes())

    await reson8.close(1011, "internal_error")
    end = await payload_of(ctx, "asr_finalize_end")
    assert end["finalize_id"] == "f1"
    error = await payload_of(ctx, "error")
    assert error["code"] == 1000
    assert error["vendor_info"]["code"] == "1011"
    assert "internal_error" in error["message"]
    await states(ctx, "disconnected", "connecting", "connected")

    await hear_frames(ctx, 50)
    await reson8.wait_for(lambda: len(reson8.audio(2)) == len(pcm(40)))
    await reson8.send(
        {"type": "transcript", "text": "Again", "is_final": True, "start_ms": 0}
    )
    result = await payload_of(ctx, "asr_result")
    # The new session's 0 is the first audio it was sent, 100 ms in.
    assert (result["text"], result["start_ms"]) == ("Again", 100)
    await ctx.assert_no_data("asr_finalize_end", timeout=0.05)


@case(props(reconnect_delay_ms=60))
async def test_audio_from_an_outage_arrives_complete_and_in_order(
    ctx: Session,
    reson8: MockReson8,
):
    await connected(ctx)
    before = await hear_frames(ctx, 40, value=1)
    await reson8.wait_for(lambda: len(reson8.audio()) == len(before))
    reson8.rejections = [(429, "Concurrent connection limit of 1 exceeded")]
    await reson8.close(1011, "internal_timeout")
    await states(ctx, "disconnected")

    # More than the writer holds (2 s), so the drain has to wait for room.
    outage = b"".join(
        [await hear_frames(ctx, 10, value=2 + i % 200) for i in range(300)]
    )
    closed = await payload_of(ctx, "error")
    assert closed["vendor_info"]["code"] == "1011"
    busy = await payload_of(ctx, "error")
    assert (busy["code"], busy["vendor_info"]["code"]) == (1000, "429")
    await states(ctx, "connecting", "disconnected", "connecting", "connected")
    after = await hear_frames(ctx, 40, value=250)

    expected = before + outage + after
    await reson8.wait_for(lambda: len(reson8.audio()) == len(expected))
    assert reson8.audio() == expected
    assert len(reson8.requests) == 3


def _fatal_rejection_case(status: int, message: str):
    @case(props(auto_connect=False))
    async def scenario(ctx: Session, reson8: MockReson8):
        reson8.rejections = [(status, message)]
        await send(ctx, "trigger_connect")
        error = await payload_of(ctx, "error")
        assert error["code"] == -1000
        assert error["vendor_info"]["code"] == str(status)
        assert "Unknown vocabulary" in error["message"] or status == 401
        assert KEY not in json.dumps(error)
        assert "proxy-pass" not in json.dumps(error)
        assert "sig=" not in json.dumps(error)
        await states(ctx, "connecting", "disconnected")

        await send(ctx, "trigger_connect")
        await states(ctx, "connecting", "disconnected")
        assert len(reson8.requests) == 1

    return scenario


test_bad_key_is_fatal_and_never_retried = _fatal_rejection_case(
    401, "Unauthorized"
)
test_bad_parameter_reason_reaches_the_error_without_secrets = _fatal_rejection_case(
    400,
    f"Unknown vocabulary: {KEY} via https://user:proxy-pass@proxy.example/v1?sig=abc",
)


PROXY_SECRET = "proxy-subscription-4f1c9e"
ENCODED_SECRET = "proxy+sub/7d2a"  # written %2B and %2F in the URL


def _proxy_rejection_case(message: str, url_query: str = ""):
    @case(props(auto_connect=False), url_query=url_query)
    async def scenario(ctx: Session, reson8: MockReson8):
        reson8.rejections = [(401, message)]
        await send(ctx, "trigger_connect")
        error = json.dumps(await payload_of(ctx, "error"))
        assert "Rejected" in error
        assert "max_tokens=4096; bypass=cache" in error
        for secret in (PROXY_SECRET, ENCODED_SECRET, quote(ENCODED_SECRET)):
            assert secret not in error

    return scenario


test_a_proxy_echoing_its_url_credential_does_not_reach_the_error = _proxy_rejection_case(
    f"Rejected: max_tokens=4096; bypass=cache; credential {PROXY_SECRET} expired;"
    f" code {ENCODED_SECRET} or {quote(ENCODED_SECRET)} unknown",
    url_query=f"subscription={PROXY_SECRET}&code={quote(ENCODED_SECRET)}",
)
test_a_bare_credential_pair_does_not_reach_the_error = _proxy_rejection_case(
    f'Rejected: max_tokens=4096; bypass=cache; subscription="{PROXY_SECRET}";'
    f" auth = Bearer {ENCODED_SECRET}"
)


@case(props(auto_connect=False))
async def test_sessions_closed_at_once_three_times_are_fatal(
    ctx: Session,
    reson8: MockReson8,
):
    reson8.close_on_open = [(1011, "internal_error")] * 3
    await send(ctx, "trigger_connect")
    codes = [(await payload_of(ctx, "error"))["code"] for _ in range(3)]
    assert codes == [1000, 1000, -1000]
    await ctx.assert_no_data("error", timeout=0.05)
    assert len(reson8.requests) == 3


@case(props(reconnect_delay_ms=50))
async def test_finalize_after_a_reconnect_flushes_the_outage_audio_first(
    ctx: Session,
    reson8: MockReson8,
):
    await connected(ctx)
    await reson8.close(1011, "internal_error")
    await states(ctx, "disconnected")
    outage = await hear_frames(ctx, 100)
    await states(ctx, "connecting", "connected")

    await send(ctx, "asr_finalize", finalize_id="f1")
    end = await payload_of(ctx, "asr_finalize_end")
    assert end["finalize_id"] == "f1"
    events = reson8.events
    flush_at = next(
        i for i, (_, kind, _) in enumerate(events) if kind == "text"
    )
    assert (
        b"".join(p for _, kind, p in events[:flush_at] if kind == "audio")
        == outage
    )


@case(props())
async def test_audio_after_a_finalize_goes_out_after_its_flush(
    ctx: Session,
    reson8: MockReson8,
):
    await connected(ctx)
    before = await hear_frames(ctx, 150, value=1)
    await send(ctx, "asr_finalize", finalize_id="f1")
    after = await hear_frames(ctx, 150, value=2)

    end = await payload_of(ctx, "asr_finalize_end")
    assert end["finalize_id"] == "f1"
    # Later audio follows in whole 40 ms batches; the last 30 ms stays batched.
    await reson8.wait_for(
        lambda: len(reson8.audio()) == len(before) + len(pcm(120))
    )
    events = reson8.events
    flush_at = next(
        i for i, (_, kind, _) in enumerate(events) if kind == "text"
    )
    assert (
        b"".join(p for _, kind, p in events[:flush_at] if kind == "audio")
        == before
    )
    assert (
        b"".join(p for _, kind, p in events[flush_at:] if kind == "audio")
        == after[: len(pcm(120))]
    )


@case(props())
async def test_a_normal_close_reconnects_without_an_error(
    ctx: Session,
    reson8: MockReson8,
):
    await connected(ctx)
    await reson8.close(1000, "")
    await states(ctx, "disconnected", "connecting", "connected")
    assert len(reson8.requests) == 2
    await ctx.assert_no_data("error", timeout=0.05)


@case(props(reconnect_delay_ms=1))
async def test_retries_go_on_without_a_fatal_error_by_default(
    ctx: Session,
    reson8: MockReson8,
):
    await connected(ctx)
    reson8.rejections = [(429, "Concurrent connection limit")] * 11
    await reson8.close(1011, "internal_error")
    codes = [
        (await payload_of(ctx, "error", timeout=3.0))["code"] for _ in range(12)
    ]
    assert codes == [1000] * 12
    await states(
        ctx,
        "disconnected",
        *["connecting", "disconnected"] * 11,
        "connecting",
        "connected",
        # The last backoff is about 2 s.
        timeout=3.0,
    )
    assert len(reson8.requests) == 13


@case(props(reconnect_max_attempts=2))
async def test_the_retry_count_restarts_after_each_handshake(
    ctx: Session,
    reson8: MockReson8,
):
    await connected(ctx)
    for _ in range(2):
        reson8.rejections = [(429, "Concurrent connection limit")]
        await reson8.close(1011, "internal_error")
        await states(
            ctx,
            "disconnected",
            "connecting",
            "disconnected",
            "connecting",
            "connected",
        )
    codes = [(await payload_of(ctx, "error"))["code"] for _ in range(4)]
    assert codes == [1000] * 4
    assert len(reson8.requests) == 5


@case(props(reconnect_max_attempts=2))
async def test_a_retry_ceiling_ends_in_one_fatal_error(
    ctx: Session,
    reson8: MockReson8,
):
    await connected(ctx)
    reson8.rejections = [(429, "Concurrent connection limit")] * 3
    await reson8.close(1011, "internal_error")
    codes = [(await payload_of(ctx, "error"))["code"] for _ in range(4)]
    assert codes == [1000, 1000, 1000, -1000]
    await ctx.assert_no_data("error", timeout=0.1)
    assert len(reson8.requests) == 3


@case(props())
async def test_finalize_end_carries_the_session_of_its_finalize(
    ctx: Session,
    reson8: MockReson8,
):
    await connected(ctx)
    reson8.confirm_flushes = False
    await hear_frames(ctx, 50)
    await send(
        ctx,
        "asr_finalize",
        finalize_id="f1",
        metadata={"session_id": "s1"},
    )
    await reson8.wait_for(lambda: reson8.flushes())
    # The next turn's audio arrives before the confirmation.
    await hear_frames(ctx, 50, session="s2")
    await reson8.wait_for(lambda: len(reson8.audio()) == len(pcm(90)))

    await reson8.send(
        {"type": "flush_confirmation", "id": reson8.flushes()[0][1]}
    )
    end = await payload_of(ctx, "asr_finalize_end")
    assert (end["finalize_id"], end["metadata"]["session_id"]) == ("f1", "s1")


# A config error is fatal, so no confirmation can come: the end is immediate.
@case(props({"bias_strength": 1.5}, finalize_timeout_ms=5000))
async def test_finalize_after_an_invalid_config_ends_at_once(
    ctx: Session,
    reson8: MockReson8,
):
    error = await payload_of(ctx, "error")
    assert error["code"] == -1000
    await send(ctx, "asr_finalize", finalize_id="f1")
    end = await payload_of(ctx, "asr_finalize_end")
    assert end["finalize_id"] == "f1"
    assert reson8.requests == []


@case(props())
async def test_connection_status_reports_vendor_metadata_without_secrets(
    ctx: Session,
    reson8: MockReson8,
):
    for state in ("connecting", "connected"):
        change = await payload_of(ctx, "connection_status_changed")
        assert change["current"] == state
        vendor = change["metadata"]["vendor_metadata"]
        assert (vendor["model"], vendor["url"]) == ("rumble-2", reson8.url)
        assert KEY not in json.dumps(change)


@case(props())
async def test_metrics_carry_connect_delay_and_the_session(
    ctx: Session,
    reson8: MockReson8,
):
    await connected(ctx)
    delay = await payload_of(ctx, "metrics")
    assert delay["metrics"]["connect_delay"] >= 0
    reson8.replies = [
        [{"type": "transcript", "text": "Done", "is_final": True}]
    ]
    await hear_frames(ctx, 50, session="s1")
    await send(
        ctx,
        "asr_finalize",
        finalize_id="f1",
        metadata={"session_id": "s1"},
    )
    seen: dict[str, dict[str, Any]] = {}
    while not {"ttfw", "ttlw"} <= set(seen):
        metrics = await payload_of(ctx, "metrics")
        for key in metrics["metrics"]:
            seen[key] = metrics
    for key in ("ttfw", "ttlw"):
        assert seen[key]["metrics"][key] >= 0
        assert seen[key]["metadata"]["session_id"] == "s1"


@case(props({"include_words": True}, reconnect_delay_ms=10))
async def test_words_are_on_the_user_audio_timeline(
    ctx: Session,
    reson8: MockReson8,
):
    await connected(ctx)
    await hear_frames(ctx, 80)
    await reson8.wait_for(lambda: len(reson8.audio()) == len(pcm(80)))
    await reson8.close(1011, "internal_error")
    await states(ctx, "disconnected", "connecting", "connected")
    await hear_frames(ctx, 40)
    await reson8.wait_for(lambda: len(reson8.audio(2)) == len(pcm(40)))

    words = [
        {"text": "hi", "start_ms": 0, "duration_ms": 15},
        {"text": "there", "start_ms": 20, "duration_ms": 20},
    ]
    await reson8.send(
        {"type": "transcript", "text": "hi", "is_final": False, "words": words},
        {
            "type": "transcript",
            "text": "hi there",
            "is_final": True,
            "words": words,
        },
    )
    interim = await payload_of(ctx, "asr_result")
    final = await payload_of(ctx, "asr_result")
    # The new session's 0 is the first audio it was sent, 80 ms in.
    shape = [("hi", 80, 15), ("there", 100, 20)]
    for result, stable in ((interim, False), (final, True)):
        assert [
            (w["word"], w["start_ms"], w["duration_ms"])
            for w in result["words"]
        ] == shape
        assert [w["stable"] for w in result["words"]] == [stable, stable]


DUMP_ONLY_DIR = tempfile.mkdtemp(prefix="reson8_dump_only_")
_dump_sent: list[bytes] = []


@case(props(dump=True, dump_path=DUMP_ONLY_DIR, reconnect_delay_ms=60))
async def _dump_across_an_outage(ctx: Session, reson8: MockReson8):
    await connected(ctx)
    sent = await hear_frames(ctx, 80, value=1)
    await reson8.wait_for(lambda: len(reson8.audio()) == len(sent))
    await reson8.close(1011, "internal_error")
    await states(ctx, "disconnected")
    sent += await hear_frames(ctx, 100, value=2)
    await states(ctx, "connecting", "connected")
    sent += await hear_frames(ctx, 50, value=3)
    await send(ctx, "asr_finalize", finalize_id="f1")
    await payload_of(ctx, "asr_finalize_end")
    _dump_sent.append(sent)


def test_dump_holds_the_received_audio_once_and_in_order() -> None:
    _dump_across_an_outage()
    with open(os.path.join(DUMP_ONLY_DIR, "reson8_asr_in.pcm"), "rb") as dump:
        assert dump.read() == _dump_sent[0]
