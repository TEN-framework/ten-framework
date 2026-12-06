#
# This file is part of TEN Framework, an open source project.
# Licensed under the Apache License, Version 2.0.
# See the LICENSE file for more information.
#
"""What Blaze receives, and what the graph receives, request by request.

Every case drives the extension through its TEN boundary (data in, data and
audio frames out) against a local endpoint (`mock_server.py`); nothing
reaches the real service.
"""

import asyncio
import os
import tempfile
from typing import Any

from .harness import (
    ERROR,
    INTERRUPTED,
    KEY,
    REQUEST_END,
    Session,
    case,
    props,
)
from .mock_server import FRAME, MockBlazeTTS

ONE_FLUSH = FRAME * 3


# ---------- the session request ----------


@case(
    props(
        {
            "model": "blaze-tts-2.5-realtime",
            "voice": "HN-Nu-1-TM",
            "language": "vi-VN",
            "sample_rate": 16000,
            "speed": 1.25,
            "future_option": "x",
            "vendor": "blaze",
            "headers": {"X-Trace": "t-1", "authorization": "Bearer other"},
        },
        headers={"X-Host": "h-1", "X-Trace": "host"},
    )
)
async def test_connects_at_start_with_model_voice_and_pcm_stream_mode(
    ctx: Session, blaze: MockBlazeTTS
):
    features = (await ctx.payload("provide_features"))["features"]
    assert (features["tts.vendor"], features["tts_model"]) == (
        "blaze",
        "blaze-tts-2.5-realtime",
    )
    await ctx.connected()
    assert blaze.requests[0]["path"] == "/v1/audio/speech/realtime"
    assert blaze.query() == {
        "model": "blaze-tts-2.5-realtime",
        "voice": "HN-Nu-1-TM",
        "language": "vi",
        "response_format": "pcm",
        "sample_rate": "16000",
        "mode": "stream",
        "speed": "1.25",
        "future_option": "x",
    }
    # params.headers win over the host's; Authorization is always the key.
    assert blaze.header("authorization") == [f"Bearer {KEY}"]
    assert blaze.header("x-trace") == ["t-1"]
    assert blaze.header("x-host") == ["h-1"]
    metrics = await ctx.payload("metrics")
    assert metrics["metrics"]["connect_delay"] >= 0
    assert KEY not in str(ctx.received)


@case(props())
async def test_defaults_are_vietnamese_24k_with_the_documented_voice(
    ctx: Session, blaze: MockBlazeTTS
):
    await ctx.connected()
    query = blaze.query()
    assert (query["model"], query["voice"], query["language"]) == (
        "blaze-tts-2-realtime",
        "HN-Nam-2-BL",
        "vi",
    )
    assert query["sample_rate"] == "24000"
    assert "speed" not in query


@case(props(url="MOCK"))
async def test_the_host_url_applies_without_params_url(
    ctx: Session, blaze: MockBlazeTTS
):
    await ctx.connected()
    assert blaze.requests[0]["path"] == "/v1/audio/speech/realtime"


@case(props(url="ws://127.0.0.1:1/v1/audio/speech/realtime"))
async def test_params_url_wins_over_the_host_url(
    ctx: Session, blaze: MockBlazeTTS
):
    await ctx.connected()
    assert blaze.accepted == 1


def _refused(params: dict[str, Any], **top: Any):
    @case(props(params, **top))
    async def scenario(ctx: Session, blaze: MockBlazeTTS):
        error = await ctx.payload("error")
        assert error["code"] == -1000
        assert error["vendor_info"]["code"] == "invalid_config"
        assert KEY not in str(error)
        await ctx.say("r1", "Hello.", end=True)
        await ctx.assert_none("tts_audio_start", wait=0.1)
        assert blaze.requests == []

    return scenario


test_blank_api_key_is_refused = _refused({"api_key": "  "})
test_unsupported_sample_rate_is_refused = _refused({"sample_rate": 11025})
test_speed_out_of_range_is_refused = _refused({"speed": 3})
test_non_pcm_format_is_refused = _refused({"response_format": "mp3"})
test_url_with_credentials_is_refused = _refused(
    {"url": f"wss://u:{KEY}@127.0.0.1:1/v1/audio/speech/realtime"}
)
test_zero_response_timeout_is_refused = _refused({}, response_timeout_ms=0)


HEADER_SECRET = "hdr-secret-0123456789abcdef"


@case(props(headers={"X-Proxy-Token": [f"Bearer {HEADER_SECRET}"]}))
async def test_a_malformed_header_is_refused_without_its_value(
    ctx: Session, blaze: MockBlazeTTS
):
    error = await ctx.payload("error")
    assert error["vendor_info"]["code"] == "invalid_config"
    assert "headers" in error["message"]
    assert HEADER_SECRET not in str(error)
    assert blaze.requests == []


# ---------- requests ----------


@case(props(dump=True, dump_path=tempfile.mkdtemp(prefix="blaze_tts_")))
async def test_streamed_text_is_appended_flushed_and_spoken_once(
    ctx: Session, blaze: MockBlazeTTS
):
    await ctx.connected()
    await ctx.say("r1", "Xin chào")
    await ctx.say("r1", " ")
    await ctx.say("r1", "bạn.", end=True)
    start = await ctx.payload("tts_audio_start", timeout=1.0)
    assert start["request_id"] == "r1"
    end = await ctx.audio_end("r1", REQUEST_END)
    ttfb = [m for m in ctx.all("metrics") if "ttfb" in m["metrics"]]
    assert len(ttfb) == 1 and ttfb[0]["metrics"]["ttfb"] >= 0
    # Whitespace waits for the text after it rather than going alone.
    assert blaze.appended() == ["Xin chào", " bạn."]
    assert blaze.flushes() == 1
    assert ctx.audio("r1") == ONE_FLUSH
    assert ctx.frames[0][1] == 24000
    assert (
        end["request_total_audio_duration_ms"] == len(ONE_FLUSH) * 1000 // 48000
    )
    assert end["request_event_interval_ms"] >= 0
    assert end["metadata"]["session_id"] == "s-1"
    await ctx.assert_none("tts_audio_end", wait=0.1)
    await ctx.assert_none("error")


@case(props())
async def test_ttfb_runs_from_the_first_text_to_the_first_audio(
    ctx: Session, blaze: MockBlazeTTS
):
    await ctx.connected()
    blaze.flush_delay_s = 0.2
    await ctx.say("r1", "Hello there.", end=True)
    await ctx.audio_end("r1", REQUEST_END)
    ttfb = [m for m in ctx.all("metrics") if "ttfb" in m["metrics"]]
    assert len(ttfb) == 1
    assert 200 <= ttfb[0]["metrics"]["ttfb"] < 1000
    assert ttfb[0]["metadata"]["session_id"] == "s-1"


@case(props())
async def test_requests_share_one_connection(ctx: Session, blaze: MockBlazeTTS):
    await ctx.connected()
    for request in ("r1", "r2", "r3"):
        await ctx.say(request, f"Sentence {request}.", end=True)
        await ctx.audio_end(request, REQUEST_END)
        assert ctx.audio(request) == ONE_FLUSH
    assert blaze.accepted == 1
    assert blaze.flushes() == 3


@case(props())
async def test_an_empty_request_ends_at_once_without_reaching_blaze(
    ctx: Session, blaze: MockBlazeTTS
):
    await ctx.connected()
    await ctx.say("empty", "")
    await ctx.say("empty", " \n")
    await ctx.say("empty", "", end=True)
    end = await ctx.audio_end("empty", REQUEST_END, timeout=0.3)
    assert end["request_total_audio_duration_ms"] == 0
    assert blaze.received() == []
    await ctx.say("after", "Next.", end=True)
    await ctx.audio_end("after", REQUEST_END)


@case(props())
async def test_queued_requests_are_spoken_in_order(
    ctx: Session, blaze: MockBlazeTTS
):
    await ctx.connected()
    blaze.flush_delay_s = 0.05
    await ctx.say("a", "First.")
    await ctx.say("b", "Second.")
    await ctx.say("a", " More.", end=True)
    await ctx.say("b", " Again.", end=True)
    await ctx.audio_end("a", REQUEST_END)
    await ctx.audio_end("b", REQUEST_END)
    assert blaze.appended() == ["First.", " More.", "Second.", " Again."]


# ---------- interruption ----------


@case(props())
async def test_a_flush_interrupts_and_drops_speech_already_queued(
    ctx: Session, blaze: MockBlazeTTS
):
    await ctx.connected()
    blaze.flush_delay_s = 0.3
    await ctx.say("old", "A long answer.", end=True)
    await blaze.wait_for(lambda: blaze.flushes() == 1)
    await ctx.flush()
    name, _ = await ctx.expect("tts_audio_end", "tts_flush_end")
    assert name == "tts_audio_end"
    assert ctx.all("tts_audio_end")[0]["reason"] == INTERRUPTED
    await ctx.payload("tts_flush_end")
    # Blaze cannot cancel: the extension moves to a fresh socket.
    await ctx.states("disconnected", "connecting", "connected")
    blaze.flush_delay_s = 0.0
    await ctx.say("new", "Short.", end=True)
    await ctx.audio_end("new", REQUEST_END)
    assert ctx.audio("new") == ONE_FLUSH
    assert ctx.audio("old") == b""
    assert [m["text"] for m in blaze.received(2) if "text" in m] == ["Short."]


@case(props())
async def test_a_flush_before_any_text_keeps_the_connection(
    ctx: Session, blaze: MockBlazeTTS
):
    await ctx.connected()
    await ctx.say("r1", " ")
    await asyncio.sleep(0.05)
    await ctx.flush()
    await ctx.audio_end("r1", INTERRUPTED)
    await ctx.payload("tts_flush_end")
    await ctx.assert_none("connection_status_changed", wait=0.1)
    assert blaze.accepted == 1


@case(props())
async def test_text_arriving_after_a_flush_does_not_block_the_next_request(
    ctx: Session, blaze: MockBlazeTTS
):
    await ctx.connected()
    blaze.answer_flush = False
    await ctx.say("r1", "Cut off")
    await blaze.wait_for(lambda: blaze.appended() == ["Cut off"])
    await ctx.flush()
    await ctx.audio_end("r1", INTERRUPTED)
    await ctx.payload("tts_flush_end")
    blaze.answer_flush = True
    await ctx.say("r1", " late text.", end=True)
    await ctx.say("r2", "Next.", end=True)
    await ctx.audio_end("r2", REQUEST_END, timeout=1.5)
    assert "late text." not in "".join(blaze.appended())


# ---------- errors ----------


def _auth_failure(server: MockBlazeTTS) -> None:
    server.on_open = [
        [
            {
                "type": "error",
                "error": {
                    "message": "Authentication failed",
                    "type": "authentication_error",
                    "code": "failed_authentication",
                },
            }
        ]
    ]


@case(props(), prepare=_auth_failure)
async def test_a_rejected_key_is_one_fatal_error_and_no_retry(
    ctx: Session, blaze: MockBlazeTTS
):
    error = await ctx.payload("error")
    assert error["code"] == -1000
    assert error["vendor_info"] == {
        "vendor": "blaze",
        "code": "failed_authentication",
        "message": "Authentication failed",
    }
    await ctx.states("connecting", "disconnected")
    await ctx.say("r1", "Hello.", end=True)
    await ctx.audio_end("r1", ERROR)
    await ctx.assert_none("error", wait=0.1)
    assert len(blaze.requests) == 1


@case(props(), prepare=lambda s: setattr(s, "rejections", [401]))
async def test_an_http_401_upgrade_is_fatal(ctx: Session, blaze: MockBlazeTTS):
    error = await ctx.payload("error")
    assert (error["code"], error["vendor_info"]["code"]) == (-1000, "401")
    await ctx.states("connecting", "disconnected")
    await ctx.assert_none("connection_status_changed", wait=0.2)
    assert len(blaze.requests) == 1


@case(props(), prepare=lambda s: setattr(s, "rejections", [503, 503]))
async def test_unavailable_service_is_retried_until_it_answers(
    ctx: Session, blaze: MockBlazeTTS
):
    for _ in range(2):
        error = await ctx.payload("error")
        assert (error["code"], error["vendor_info"]["code"]) == (1000, "503")
    await ctx.say("r1", "Hello.", end=True)
    await ctx.audio_end("r1", REQUEST_END, timeout=1.5)
    assert blaze.accepted == 1


def _bad_voice(server: MockBlazeTTS) -> None:
    server.append_replies = [
        [
            {
                "type": "error",
                "error": {
                    "message": "Something went wrong.",
                    "type": "api_error",
                    "code": "failed_request",
                },
            }
        ]
    ]


@case(props(), prepare=_bad_voice)
async def test_a_synthesis_error_ends_the_request_and_the_next_one_works(
    ctx: Session, blaze: MockBlazeTTS
):
    await ctx.connected()
    await ctx.say("r1", "Hello.")
    error = await ctx.payload("error")
    assert (error["id"], error["code"]) == ("r1", 1000)
    assert error["vendor_info"]["code"] == "failed_request"
    await ctx.audio_end("r1", ERROR)
    await ctx.say("r1", " World.", end=True)
    await ctx.say("r2", "Again.", end=True)
    await ctx.audio_end("r2", REQUEST_END, timeout=1.5)
    assert ctx.audio("r2") == ONE_FLUSH
    # Whatever Blaze still holds of the failed text goes with the old socket.
    assert blaze.accepted == 2
    await ctx.assert_none("tts_audio_end", wait=0.1)


@case(props())
async def test_a_close_during_a_request_ends_it_and_reconnects(
    ctx: Session, blaze: MockBlazeTTS
):
    await ctx.connected()
    blaze.answer_flush = False
    await ctx.say("r1", "Hello.", end=True)
    await blaze.wait_for(lambda: blaze.flushes() == 1)
    await blaze.close(1011, "upstream gone")
    error = await ctx.payload("error")
    assert (error["id"], error["code"]) == ("r1", 1000)
    await ctx.audio_end("r1", ERROR)
    await ctx.states("disconnected", "connecting", "connected")
    blaze.answer_flush = True
    await ctx.say("r2", "Again.", end=True)
    await ctx.audio_end("r2", REQUEST_END)


@case(props())
async def test_a_normal_close_while_idle_reconnects_without_an_error(
    ctx: Session, blaze: MockBlazeTTS
):
    await ctx.connected()
    await blaze.close(1000, "idle")
    await ctx.states("disconnected", "connecting", "connected")
    await ctx.assert_none("error")


@case(props(response_timeout_ms=200))
async def test_an_unanswered_flush_times_out_as_an_error(
    ctx: Session, blaze: MockBlazeTTS
):
    await ctx.connected()
    blaze.answer_flush = False
    await ctx.say("r1", "Hello.", end=True)
    error = await ctx.payload("error", timeout=1.0)
    assert error["vendor_info"]["code"] == "response_timeout"
    await ctx.audio_end("r1", ERROR)
    blaze.answer_flush = True
    await ctx.say("r2", "Again.", end=True)
    await ctx.audio_end("r2", REQUEST_END, timeout=1.5)


# ---------- dump ----------

DUMP_DIR = tempfile.mkdtemp(prefix="blaze_tts_dump_")


@case(props(dump=True, dump_path=DUMP_DIR))
async def _dump_scenario(ctx: Session, blaze: MockBlazeTTS):
    await ctx.connected()
    for request in ("d1", "d2"):
        await ctx.say(request, "Hello.", end=True)
        await ctx.audio_end(request, REQUEST_END)


def test_each_request_is_dumped_to_its_own_file() -> None:
    _dump_scenario()
    for request in ("d1", "d2"):
        path = os.path.join(DUMP_DIR, f"blaze_tts_{request}.pcm")
        with open(path, "rb") as f:
            assert f.read() == ONE_FLUSH
