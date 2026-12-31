#
# This file is part of TEN Framework, an open source project.
# Licensed under the Apache License, Version 2.0.
# See the LICENSE file for more information.
#
"""What Muse receives, and what the rest of the graph receives, in a session.

Every case drives the extension through its TEN boundary (data and audio
frames in, data out) against a local Muse service (`mock_server.py`);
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

from .mock_server import MockMuse, available_port

KEY = "fake-key-for-the-local-mock"
DUMP_DIR = tempfile.mkdtemp(prefix="muse_dump_")
ADDON = "muse_asr_python"
SCENARIO_TIMEOUT_S = 5.0


class Session(AsyncExtensionTester):
    """Runs one scenario and records every data message the extension sends."""

    def __init__(self, scenario, server: MockMuse) -> None:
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


Scenario = Callable[[Session, MockMuse], Awaitable[None]]


def props(params: dict[str, Any] | None = None, **top: Any) -> dict[str, Any]:
    return {
        "finalize_timeout_ms": 300,
        "reconnect_delay_ms": 10,
        **top,
        "params": {"api_key": KEY, **(params or {})},
    }


def case(properties: dict[str, Any]):
    """Turn an async scenario into a test run against a fresh mock service."""

    def decorator(scenario: Scenario):
        def test() -> None:
            config = json.loads(json.dumps(properties))
            server = MockMuse(available_port())
            config["params"].setdefault("url", server.url)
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


# ---------- the session handshake ----------


@case(
    props(
        {
            "keywords": ["Northstar Dental", "Dr. Ibarra"],
            "speakerLabelEmissionMode": "FAST",
            "mode": "PUSH_TO_TALK",
            "audioEncoding": "OGG_OPUS",
        },
        language="en-GB",
        hotwords=["Siobhan|10", "Northstar Dental"],
    ),
)
async def test_handshake_pins_the_stream_and_carries_the_options(
    ctx: Session, muse: MockMuse
):
    features = (await payload_of(ctx, "provide_features"))["features"]
    assert features["asr.vendor"] == "muse"
    await connected(ctx)

    assert muse.handshakes() == [
        {
            "mode": "ENDPOINTING",
            "audioEncoding": "PCM_16KHZ",
            "partialMode": "CUMULATIVE",
            "emitAudioProgress": False,
            "model": "muse-voice-transcribe-1.0",
            "keywords": ["Siobhan", "Northstar Dental", "Dr. Ibarra"],
            "languageBias": ["English"],
            "speakerLabelEmissionMode": "FAST",
            "authorization": {"accessToken": f"Bearer {KEY}"},
        },
    ]
    # The key travels only in the handshake frame.
    assert all(
        name != "authorization" for name, _ in muse.requests[0]["headers"]
    )


@case(props({"api_key": f"Bearer {KEY}"}))
async def test_a_key_given_with_its_bearer_prefix_is_sent_once(
    ctx: Session, muse: MockMuse
):
    await connected(ctx)
    assert muse.handshakes()[0]["authorization"] == {
        "accessToken": f"Bearer {KEY}"
    }


def _language_case(params: dict[str, Any], top: str, expected: list[str]):
    @case(props(params, language=top))
    async def scenario(ctx: Session, muse: MockMuse):
        await connected(ctx)
        assert muse.handshakes()[0].get("languageBias", []) == expected

    return scenario


test_language_auto_is_left_to_the_vendor = _language_case(
    {"language": "auto"}, "fr-FR", []
)
test_params_language_wins_and_is_named = _language_case(
    {"language": "ES-mx"}, "fr-FR", ["Spanish"]
)
test_a_language_bias_list_is_named_in_order = _language_case(
    {"language_bias": ["zh-CN", "english", "en-US"]},
    "fr-FR",
    ["Mandarin Chinese", "English"],
)
test_top_level_language_is_used_alone = _language_case(
    {}, "ja-JP", ["Japanese"]
)
# A deployment-wide default language the model does not support.
test_unusable_top_level_language_means_auto = _language_case({}, "sw-KE", [])


def _refused_request_case(params: dict[str, Any]):
    @case(props(params))
    async def scenario(ctx: Session, muse: MockMuse):
        error = await payload_of(ctx, "error")
        assert error["code"] == -1000
        assert error["vendor_info"]["vendor"] == "muse"
        await states(ctx, "connecting", "disconnected")
        await asyncio.sleep(0.05)
        assert muse.requests == []
        assert ctx.unread("error") == []

    return scenario


# Each one is a session the vendor would take but cannot serve: it accepts an
# unknown language in silence, so the extension refuses it.
test_unsupported_language_is_refused = _refused_request_case(
    {"language": "Klingon"}
)
test_unsupported_language_bias_is_refused = _refused_request_case(
    {"language_bias": ["English", "Swahili"]}
)
test_unknown_model_is_refused = _refused_request_case(
    {"model": "muse-spark-1.3"}
)
test_blank_api_key_is_refused = _refused_request_case({"api_key": " "})
test_a_plain_ws_url_to_another_host_is_refused = _refused_request_case(
    {"url": "ws://muse.example/v1/asr/realtime"}
)


# ---------- results ----------


@case(props(language="en-GB"))
async def test_partials_then_one_final_per_vendor_turn(
    ctx: Session, muse: MockMuse
):
    await connected(ctx)
    await hear_frames(ctx, 400, session="s1")
    await muse.wait_for(lambda: len(muse.audio()) == 400 * 32)
    await muse.turn(
        0, "Hello, can you hear me?", 100, 380, ("Hello", "Hello can")
    )
    first, second, final = [await payload_of(ctx, "asr_result") for _ in "123"]
    assert [(r["text"], r["final"]) for r in (first, second, final)] == [
        ("Hello", False),
        ("Hello can", False),
        ("Hello, can you hear me?", True),
    ]
    assert final["metadata"]["session_id"] == "s1"
    assert final["metadata"]["asr_info"]["vendor"] == "muse"
    assert final["language"] == "en-GB"
    # The vendor's second turn starts with a space.
    await muse.turn(1, " Good, thanks.", 390, 400, (" Good",))
    partial, final = [await payload_of(ctx, "asr_result") for _ in "12"]
    assert (partial["text"], final["text"]) == ("Good", "Good, thanks.")
    assert ctx.unread("asr_result") == []


@case(props())
async def test_a_repeated_speech_complete_sends_one_final(
    ctx: Session, muse: MockMuse
):
    await connected(ctx)
    await muse.turn(0, "Once.", 0, 0)
    await muse.send(
        {"type": "speechComplete", "turnId": 0, "transcript": "Once."}
    )
    assert (await payload_of(ctx, "asr_result"))["final"] is True
    await asyncio.sleep(0.05)
    assert ctx.unread("asr_result") == []


@case(props())
async def test_timestamps_come_from_the_vendor_audio_position(
    ctx: Session, muse: MockMuse
):
    await connected(ctx)
    await hear_frames(ctx, 400)
    await muse.wait_for(lambda: len(muse.audio()) == 400 * 32)
    await muse.turn(0, "Hi.", 120, 360)
    result = await payload_of(ctx, "asr_result")
    assert (result["start_ms"], result["duration_ms"]) == (120, 240)


@case(props())
async def test_silence_keeps_a_quiet_stream_alive_and_is_left_out_of_times(
    ctx: Session, muse: MockMuse
):
    await connected(ctx)
    await hear_frames(ctx, 200)
    # Nothing arrives for a while: the vendor still hears real-time silence.
    await muse.wait_for(lambda: muse.silence_ms() >= 300, timeout=1.5)
    await hear_frames(ctx, 200)
    await muse.wait_for(lambda: len(muse.audio()) == 400 * 32)
    sent_before = 200 + muse.silence_ms()
    # A turn that starts with the second stretch of speech.
    await muse.turn(0, "Again.", sent_before, sent_before + 200)
    result = await payload_of(ctx, "asr_result")
    assert result["start_ms"] == 200
    assert result["duration_ms"] == 200


@case(props())
async def test_a_final_at_the_end_of_the_stream_ends_the_open_turn(
    ctx: Session, muse: MockMuse
):
    await connected(ctx)
    await muse.send(
        {"type": "speechStart", "turnId": 3, "audioProcessedMs": 0},
        {"type": "transcript", "transcript": "Cut", "final": False},
        {"type": "transcript", "transcript": "Cut off", "final": True},
    )
    partial, final = [await payload_of(ctx, "asr_result") for _ in "12"]
    assert (partial["final"], final["text"], final["final"]) == (
        False,
        "Cut off",
        True,
    )


# ---------- finalize ----------


@case(props(finalize_timeout_ms=2000))
async def test_a_finalize_with_no_open_turn_ends_at_once(
    ctx: Session, muse: MockMuse
):
    await connected(ctx)
    await muse.turn(0, "Done already.", 0, 0)
    await payload_of(ctx, "asr_result")
    await finalize(ctx, "f1", session="s9")
    end = await payload_of(ctx, "asr_finalize_end", timeout=0.2)
    assert end["finalize_id"] == "f1"
    assert end["metadata"]["session_id"] == "s9"


@case(props(finalize_timeout_ms=2000))
async def test_a_turn_ended_before_its_finalize_reports_no_wait_for_the_last_word(
    ctx: Session, muse: MockMuse
):
    await connected(ctx)
    await payload_of(ctx, "metrics")  # connect_delay
    await hear_frames(ctx, 40)
    await muse.turn(0, "Ended by the vendor.", 0, 40)
    await payload_of(ctx, "asr_result")
    assert "ttfw" in (await payload_of(ctx, "metrics"))["metrics"]
    await finalize(ctx, "f1")
    await payload_of(ctx, "asr_finalize_end")
    assert (await payload_of(ctx, "metrics"))["metrics"]["ttlw"] == 0
    # A second finalize with no new final has nothing to measure.
    await finalize(ctx, "f2")
    await payload_of(ctx, "asr_finalize_end")
    # The next turn's final is not timed from either finalize.
    await muse.turn(1, "Much later.", 40, 40)
    await payload_of(ctx, "asr_result")
    await asyncio.sleep(0.05)
    assert [m for m in ctx.unread("metrics") if "ttlw" in m["metrics"]] == []


@case(props(finalize_timeout_ms=2000))
async def test_a_finalize_ends_after_the_final_of_the_open_turn(
    ctx: Session, muse: MockMuse
):
    await connected(ctx)
    await muse.send({"type": "speechStart", "turnId": 0, "audioProcessedMs": 0})
    await muse.send(
        {"type": "transcript", "transcript": "Wait", "final": False}
    )
    await payload_of(ctx, "asr_result")
    await hear_frames(ctx, 30)
    await finalize(ctx, "f1")
    # The tail of the turn is sent with the finalize, not held for a batch.
    await muse.wait_for(lambda: len(muse.audio()) == 30 * 32)
    await asyncio.sleep(0.1)
    assert ctx.unread("asr_finalize_end") == []
    await muse.send(
        {"type": "speechComplete", "turnId": 0, "transcript": "Wait for it."}
    )
    name, payload = await ctx.expect(
        "asr_result", "asr_finalize_end", timeout=0.5
    )
    assert (name, payload["final"]) == ("asr_result", True)
    end = await payload_of(ctx, "asr_finalize_end")
    assert (end["finalize_id"], end["metadata"]["session_id"]) == ("f1", "s1")


@case(props(finalize_timeout_ms=100))
async def test_a_finalize_without_a_final_ends_on_time(
    ctx: Session, muse: MockMuse
):
    await connected(ctx)
    await muse.send({"type": "speechStart", "turnId": 0, "audioProcessedMs": 0})
    await asyncio.sleep(0.05)
    await finalize(ctx, "f1")
    end = await payload_of(ctx, "asr_finalize_end", timeout=0.5)
    assert end["finalize_id"] == "f1"
    # The late final still goes out, and ends no finalize a second time.
    await muse.send(
        {"type": "speechComplete", "turnId": 0, "transcript": "Late."}
    )
    assert (await payload_of(ctx, "asr_result"))["text"] == "Late."
    await asyncio.sleep(0.05)
    assert ctx.unread("asr_finalize_end") == []


@case(props(finalize_timeout_ms=2000))
async def test_two_finalizes_end_once_each_with_their_own_ids(
    ctx: Session, muse: MockMuse
):
    await connected(ctx)
    await muse.send({"type": "speechStart", "turnId": 0, "audioProcessedMs": 0})
    await asyncio.sleep(0.05)
    await finalize(ctx, "f1", session="a")
    await finalize(ctx, "f2", session="b")
    await muse.send(
        {"type": "speechComplete", "turnId": 0, "transcript": "Hi."}
    )
    ends = [await payload_of(ctx, "asr_finalize_end") for _ in "12"]
    assert [(e["finalize_id"], e["metadata"]["session_id"]) for e in ends] == [
        ("f1", "a"),
        ("f2", "b"),
    ]
    await asyncio.sleep(0.05)
    assert ctx.unread("asr_finalize_end") == []


@case(props(finalize_timeout_ms=5000))
async def test_a_vendor_close_ends_a_pending_finalize_once_and_reconnects(
    ctx: Session, muse: MockMuse
):
    await connected(ctx)
    await muse.send({"type": "speechStart", "turnId": 0, "audioProcessedMs": 0})
    await asyncio.sleep(0.05)
    await finalize(ctx, "f1")
    await muse.close(1011, "internal error")
    end = await payload_of(ctx, "asr_finalize_end", timeout=0.5)
    assert end["finalize_id"] == "f1"
    await states(ctx, "disconnected", "connecting", "connected")
    assert ctx.unread("asr_finalize_end") == []


@case(props({"language": "Klingon"}, finalize_timeout_ms=5000))
async def test_a_finalize_after_an_invalid_config_ends_at_once(
    ctx: Session, muse: MockMuse
):
    await payload_of(ctx, "error")
    await finalize(ctx, "f1")
    end = await payload_of(ctx, "asr_finalize_end", timeout=0.5)
    assert end["finalize_id"] == "f1"


# ---------- errors and reconnection ----------


def _handshake_refused_case(event: dict[str, Any], close: int, fatal: bool):
    @case(props())
    async def scenario(ctx: Session, muse: MockMuse):
        muse.handshake_errors.append((event, close))
        error = await payload_of(ctx, "error")
        assert error["code"] == (-1000 if fatal else 1000)
        assert error["vendor_info"]["vendor"] == "muse"
        assert error["vendor_info"]["code"] == (
            event.get("errorCode") or event.get("errorType")
        )
        assert error["vendor_info"]["message"] == event["message"]
        if fatal:
            await states(ctx, "connecting", "disconnected")
            await asyncio.sleep(0.1)
            assert len(muse.handshakes()) == 1
        else:
            await states(
                ctx, "connecting", "disconnected", "connecting", "connected"
            )

    return scenario


test_an_invalid_key_is_fatal = _handshake_refused_case(
    {
        "message": "Unauthorized",
        "errorType": "authentication_error",
        "errorCode": "invalid_api_key",
    },
    1008,
    True,
)
test_an_account_without_billing_is_fatal = _handshake_refused_case(
    {
        "message": "Billing is not configured",
        "errorCode": "billing_not_configured",
    },
    1011,
    True,
)
test_a_malformed_handshake_is_fatal = _handshake_refused_case(
    {
        "message": "Malformed handshake request",
        "errorType": "invalid_request_error",
    },
    1008,
    True,
)
# The error type decides even when the close code alone would be retried.
test_a_permission_error_is_fatal_whatever_the_close = _handshake_refused_case(
    {"message": "Forbidden", "errorType": "permission_error"},
    1011,
    True,
)
test_a_rate_limit_is_retried = _handshake_refused_case(
    {"message": "Too many streams", "errorType": "rate_limit_error"},
    1013,
    False,
)
test_a_server_error_is_retried = _handshake_refused_case(
    {"message": "Internal error", "errorType": "server_error"},
    1011,
    False,
)


@case(props())
async def test_a_vendor_error_mid_session_is_reported_with_its_code(
    ctx: Session, muse: MockMuse
):
    await connected(ctx)
    await muse.send(
        {
            "type": "error",
            "message": "backend failed",
            "errorType": "server_error",
            "errorCode": "internal",
        }
    )
    await muse.close(1011, "Internal Error")
    error = await payload_of(ctx, "error")
    assert error["code"] == 1000
    assert error["vendor_info"]["code"] == "internal"
    assert error["vendor_info"]["message"] == "backend failed"
    await states(ctx, "disconnected", "connecting", "connected")


@case(props())
async def test_a_too_fast_stream_close_is_fatal(ctx: Session, muse: MockMuse):
    await connected(ctx)
    await muse.close(1008, "Streaming policy violation")
    error = await payload_of(ctx, "error")
    assert error["code"] == -1000
    assert error["vendor_info"]["code"] == "1008"
    await states(ctx, "disconnected")
    await asyncio.sleep(0.1)
    assert muse.accepted == 1


@case(props())
async def test_a_normal_close_reconnects_without_an_error(
    ctx: Session, muse: MockMuse
):
    await connected(ctx)
    await muse.close(1000, "")
    await states(ctx, "disconnected", "connecting", "connected")
    assert ctx.unread("error") == []


@case(props())
async def test_turn_ids_start_again_on_a_new_session(
    ctx: Session, muse: MockMuse
):
    await connected(ctx)
    await muse.turn(0, "First.", 0, 0)
    assert (await payload_of(ctx, "asr_result"))["text"] == "First."
    await muse.close(1011, "Max session duration reached")
    await states(ctx, "disconnected", "connecting", "connected")
    await muse.turn(0, "Second.", 0, 0)
    assert (await payload_of(ctx, "asr_result"))["text"] == "Second."


@case(props(reconnect_delay_ms=1))
async def test_retries_go_on_without_a_fatal_error_by_default(
    ctx: Session, muse: MockMuse
):
    muse.handshake_errors += [({"message": "busy"}, 1011)] * 5
    for _ in range(5):
        error = await payload_of(ctx, "error")
        assert error["code"] == 1000
    await muse.wait_for(lambda: len(muse.handshakes()) == 6)
    await states(
        ctx, *["connecting", "disconnected"] * 5, "connecting", "connected"
    )


@case(props(reconnect_max_attempts=2))
async def test_the_retry_count_restarts_after_each_handshake(
    ctx: Session, muse: MockMuse
):
    await connected(ctx)
    # Two cycles: without the restart the second would exceed the ceiling.
    for _ in range(2):
        muse.handshake_errors.append(({"message": "busy"}, 1011))
        await muse.close(1011, "internal error")
        await muse.wait_for(
            lambda n=len(muse.handshakes()): len(muse.handshakes()) >= n + 2
        )
    assert all(e["code"] == 1000 for e in ctx.unread("error"))


@case(props(reconnect_max_attempts=2))
async def test_a_retry_ceiling_ends_in_one_fatal_error(
    ctx: Session, muse: MockMuse
):
    muse.handshake_errors += [({"message": "busy"}, 1011)] * 3
    errors = [await payload_of(ctx, "error") for _ in range(4)]
    assert [e["code"] for e in errors] == [1000, 1000, 1000, -1000]
    await asyncio.sleep(0.1)
    assert len(muse.handshakes()) == 3


# ---------- metadata, metrics, audio ----------


@case(props())
async def test_connection_status_reports_vendor_metadata_without_secrets(
    ctx: Session, muse: MockMuse
):
    await states(ctx, "connecting")
    change = await payload_of(ctx, "connection_status_changed")
    assert change["current"] == "connected"
    vendor = change["metadata"]["vendor_metadata"]
    assert vendor["model"] == "muse-voice-transcribe-1.0"
    assert vendor["url"] == muse.url
    assert vendor["session_id"] == "mock/1"
    assert KEY not in json.dumps(ctx.received)


@case(props())
async def test_metrics_carry_connect_delay_and_the_session(
    ctx: Session, muse: MockMuse
):
    await connected(ctx)
    metrics = await payload_of(ctx, "metrics")
    assert metrics["metrics"].get("connect_delay", -1) >= 0
    await hear_frames(ctx, 40, session="s1")
    await muse.wait_for(lambda: len(muse.audio()) >= 40 * 32)
    await muse.send({"type": "speechStart", "turnId": 0, "audioProcessedMs": 0})
    await muse.send(
        {"type": "transcript", "transcript": "Hello", "final": False}
    )
    await payload_of(ctx, "asr_result")
    ttfw = await payload_of(ctx, "metrics")
    assert "ttfw" in ttfw["metrics"]
    assert ttfw["metadata"]["session_id"] == "s1"


@case(props(reconnect_delay_ms=50))
async def test_audio_from_an_outage_arrives_complete_and_in_order(
    ctx: Session, muse: MockMuse
):
    await connected(ctx)
    before = await hear_frames(ctx, 40, value=1)
    await muse.wait_for(lambda: len(muse.audio(1)) == len(before))
    await muse.close(1011, "internal error")
    await states(ctx, "disconnected")
    during = await hear_frames(ctx, 40, value=2)
    await states(ctx, "connecting", "connected")
    after = await hear_frames(ctx, 40, value=3)
    await muse.wait_for(lambda: len(muse.audio(2)) == len(during) + len(after))
    assert muse.audio(1) == before
    assert muse.audio(2) == during + after


STOP_RUN: list[bytes] = []


def test_stop_ends_the_stream_after_the_tail_of_the_audio() -> None:
    """Stopping the extension flushes the audio and sends endStream."""
    server = MockMuse(available_port())

    async def scenario(ctx: Session, muse: MockMuse) -> None:
        await connected(ctx)
        STOP_RUN.append(await hear_frames(ctx, 30))
        # Frames still queued in the base class at stop are not sent; these
        # three have been handled once the next one would be.
        await asyncio.sleep(0.1)

    config = props()
    config["params"]["url"] = server.url
    server.start()
    try:
        session = Session(scenario, server)
        session.set_test_mode_single(ADDON, json.dumps(config))
        session.run()
    finally:
        server.stop()
    if session.failure is not None:
        raise session.failure
    on_first = [
        (k, p) for n, k, p in server.events if n == 1 and k != "silence"
    ]
    kinds = [
        k if k == "audio" else p.get("type", "handshake") for k, p in on_first
    ]
    assert kinds[-1] == "endStream"
    assert b"".join(p for k, p in on_first if k == "audio") == STOP_RUN[-1]


DUMP_ONLY_DIR = os.path.join(DUMP_DIR, "raw")
DUMP_SENT: list[bytes] = []


@case(props(dump=True, dump_path=DUMP_ONLY_DIR))
async def _dump_one_turn(ctx: Session, muse: MockMuse):
    await connected(ctx)
    DUMP_SENT.append(await hear_frames(ctx, 80, value=5))
    await muse.wait_for(lambda: len(muse.audio()) == len(DUMP_SENT[0]))


def test_dump_holds_the_sent_audio_without_silence() -> None:
    """The dump is written out when the extension stops: read it after the run."""
    _dump_one_turn()
    with open(os.path.join(DUMP_ONLY_DIR, "muse_asr_in.pcm"), "rb") as dump:
        assert dump.read() == DUMP_SENT[0]
