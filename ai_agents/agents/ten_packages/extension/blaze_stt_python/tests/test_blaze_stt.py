#
# This file is part of TEN Framework, an open source project.
# Licensed under the Apache License, Version 2.0.
# See the LICENSE file for more information.
#
"""What Blaze receives, and what the graph receives, in a session.

Every case drives the extension through its TEN boundary (data and audio
frames in, data out) against a local endpoint (`mock_server.py`); nothing
reaches the real service.
"""

import asyncio
import os
import tempfile
from typing import Any
from unittest.mock import patch

from .harness import KEY, Session, case, pcm, props
from .mock_server import MockBlazeSTT

DUMP_DIR = tempfile.mkdtemp(prefix="blaze_stt_dump_")


# ---------- the session request ----------


@case(
    props(
        {
            "language": "vi-VN",
            "topic": "Banking",
            "context": " Card support line ",
            "keywords": "Blaze, HbA1c",
            "languages": ["vi", "EN"],
            "turn_detection": {"type": "auto", "eagerness": "high"},
            "future_option": 3,
            "vendor": "blaze",
            "headers": {"X-Trace": "t-1", "authorization": "Bearer other"},
        },
        language="th-TH",
    )
)
async def test_request_carries_model_language_auth_and_one_session_update(
    ctx: Session, blaze: MockBlazeSTT
):
    features = (await ctx.payload("provide_features"))["features"]
    assert features["asr.vendor"] == "blaze"
    assert features["asr.model"] == "blaze-stt-1.5-realtime"
    await ctx.connected()
    assert blaze.requests[0]["path"] == "/v1/audio/transcriptions/realtime"
    assert blaze.query() == {
        "model": "blaze-stt-1.5-realtime",
        "language": "vi",
    }
    # params.language wins over the host's language; the protocol's
    # Authorization wins over a custom one.
    assert blaze.header("authorization") == [f"Bearer {KEY}"]
    assert blaze.header("x-trace") == ["t-1"]
    assert blaze.texts() == [
        {
            "type": "session.update",
            "session": {
                "topic": "Banking",
                "context": "Card support line",
                "keywords": ["Blaze", "HbA1c"],
                "languages": ["vi", "en"],
                "turn_detection": {"type": "auto", "eagerness": "high"},
                "future_option": 3,
            },
        }
    ]


@case(props(language="en-US", hotwords=["Blaze|5", " ", "HbA1c"]))
async def test_the_host_language_and_hotwords_apply_without_params(
    ctx: Session, blaze: MockBlazeSTT
):
    await ctx.connected()
    assert blaze.query()["language"] == "en"
    assert blaze.texts() == [
        {"type": "session.update", "session": {"keywords": ["Blaze", "HbA1c"]}}
    ]


@case(props({"keywords": ["HbA1c"]}, language="zh-CN", hotwords=["HbA1c"]))
async def test_a_host_language_blaze_lacks_means_detection_not_an_error(
    ctx: Session, blaze: MockBlazeSTT
):
    await ctx.connected()
    assert blaze.query()["language"] == "auto"
    assert blaze.texts()[0]["session"]["keywords"] == ["HbA1c"]
    await ctx.assert_none("error")


@case(props())
async def test_without_session_options_nothing_but_audio_is_sent(
    ctx: Session, blaze: MockBlazeSTT
):
    await ctx.connected()
    sent = await ctx.hear_ms(50)
    await blaze.wait_for(lambda: blaze.audio() == sent)
    assert blaze.texts() == []
    assert blaze.query()["language"] == "vi"


def _refused(params: dict[str, Any], mentions: str = "", **top: Any):
    @case(props(params, **top))
    async def scenario(ctx: Session, blaze: MockBlazeSTT):
        error = await ctx.payload("error")
        assert error["code"] == -1000
        assert mentions in error["message"]
        assert error["vendor_info"]["vendor"] == "blaze"
        assert error["vendor_info"]["code"] == "invalid_config"
        assert KEY not in str(error)
        await ctx.states("connecting", "disconnected")
        await ctx.send("asr_finalize", finalize_id="f0")
        end = await ctx.payload("asr_finalize_end")
        assert end["finalize_id"] == "f0"
        await ctx.assert_none("error")
        assert blaze.requests == []

    return scenario


test_blank_api_key_is_refused = _refused({"api_key": " "})
test_unsupported_language_is_refused = _refused({"language": "zh-CN"})
test_other_sample_rate_is_refused = _refused({"sample_rate": 8000})
test_url_with_credentials_is_refused = _refused(
    {"url": "wss://user:pw@127.0.0.1:1/v1/audio/transcriptions/realtime"}
)
test_unknown_turn_detection_is_refused = _refused(
    {"turn_detection": {"type": "sometimes"}}
)
test_keywords_of_numbers_are_refused = _refused(
    {"keywords": [1, 2]}, mentions="params.keywords"
)
test_zero_finalize_timeout_is_refused = _refused({}, finalize_timeout_ms=0)


# ---------- results ----------


@case(props({"language": "en"}))
async def test_partials_replace_and_done_is_final_on_the_user_timeline(
    ctx: Session, blaze: MockBlazeSTT
):
    await ctx.connected()
    await ctx.hear_ms(300, session="s-1")
    await blaze.wait_for(lambda: len(blaze.audio()) == len(pcm(300)))
    await blaze.send(
        {"type": "transcript.text.partial", "text": "Hel"},
        {"type": "transcript.text.partial", "text": "  "},
        {"type": "transcript.text.partial", "text": " Hello the"},
        {
            "type": "transcript.text.done",
            "text": " Hello there.",
            "start_ms": 40,
            "end_ms": 260,
        },
    )
    results = [await ctx.payload("asr_result") for _ in range(3)]
    assert [(r["text"], r["final"], r["language"]) for r in results] == [
        ("Hel", False, "en-US"),
        ("Hello the", False, "en-US"),
        ("Hello there.", True, "en-US"),
    ]
    final = results[2]
    assert (final["start_ms"], final["duration_ms"]) == (40, 220)
    assert final["words"] == []
    assert final["metadata"]["session_id"] == "s-1"
    assert final["metadata"]["asr_info"]["vendor"] == "blaze"
    # One id per turn: interims share the final's id.
    assert results[0]["id"] == results[1]["id"] == final["id"]
    await ctx.assert_none("asr_result")


@case(props({"diarize": True}))
async def test_a_diarized_speaker_is_reported_under_asr_info(
    ctx: Session, blaze: MockBlazeSTT
):
    await ctx.connected()
    await ctx.hear_ms(100)
    await blaze.send(
        {
            "type": "transcript.text.done",
            "text": "Xin chào.",
            "speaker": 2,
            "start_ms": 0,
            "end_ms": 90,
        }
    )
    result = await ctx.payload("asr_result")
    assert result["language"] == "vi-VN"
    assert result["metadata"]["asr_info"]["speaker"] == "2"


@case(props({"language": "auto"}))
async def test_detected_language_is_left_empty_when_blaze_detects_it(
    ctx: Session, blaze: MockBlazeSTT
):
    await ctx.connected()
    assert blaze.query()["language"] == "auto"
    await blaze.send(
        {
            "type": "transcript.text.done",
            "text": "Hi",
            "start_ms": 0,
            "end_ms": 1,
        }
    )
    assert (await ctx.payload("asr_result"))["language"] == ""


# ---------- finalize ----------


@case(props(dump=True, dump_path=DUMP_DIR))
async def test_finalize_commits_after_earlier_audio_and_ends_once_after_the_final(
    ctx: Session, blaze: MockBlazeSTT
):
    await ctx.connected()
    blaze.commit_replies = [
        [
            {
                "type": "transcript.text.done",
                "text": "Xong rồi.",
                "start_ms": 0,
                "end_ms": 240,
            }
        ]
    ]
    sent = await ctx.hear_ms(250, session="s-9")
    await ctx.send(
        "asr_finalize", finalize_id="f1", metadata={"session_id": "s-fin"}
    )
    name, result = await ctx.expect("asr_result", "asr_finalize_end")
    assert (name, result["text"], result["final"]) == (
        "asr_result",
        "Xong rồi.",
        True,
    )
    name, end = await ctx.expect("asr_result", "asr_finalize_end")
    assert (name, end["finalize_id"]) == ("asr_finalize_end", "f1")
    # The end carries the finalize's own metadata, not the audio's.
    assert end["metadata"]["session_id"] == "s-fin"

    events = blaze.events
    commit_at = next(
        i for i, (_, kind, _) in enumerate(events) if kind == "text"
    )
    before = b"".join(p for _, kind, p in events[:commit_at] if kind == "audio")
    assert before == sent
    assert events[commit_at][2] == {"type": "input_audio.commit"}
    await ctx.assert_none("asr_finalize_end")
    metric_names = [
        list(m["metrics"]) for n, m in ctx.received if n == "metrics"
    ]
    assert ["ttlw"] in metric_names


@case(props(finalize_timeout_ms=3000))
async def test_an_empty_done_acknowledges_a_finalize_without_a_result(
    ctx: Session, blaze: MockBlazeSTT
):
    await ctx.connected()
    await ctx.hear_ms(50)
    await ctx.send("asr_finalize", finalize_id="quiet")
    end = await ctx.payload("asr_finalize_end")
    assert end["finalize_id"] == "quiet"
    await ctx.assert_none("asr_result")


@case(props(finalize_timeout_ms=100))
async def test_finalize_without_an_answer_ends_on_time(
    ctx: Session, blaze: MockBlazeSTT
):
    await ctx.connected()
    blaze.answer_commits = False
    await ctx.hear_ms(50)
    await ctx.send("asr_finalize", finalize_id="late")
    end = await ctx.payload("asr_finalize_end", timeout=1.0)
    assert end["finalize_id"] == "late"
    await blaze.send({"type": "transcript.text.done", "text": ""})
    await ctx.assert_none("asr_finalize_end", wait=0.1)


@case(props(finalize_timeout_ms=150))
async def test_interim_results_hold_a_finalize_open_past_its_timeout(
    ctx: Session, blaze: MockBlazeSTT
):
    """Blaze is still working through audio sent before the commit."""
    await ctx.connected()
    blaze.answer_commits = False
    await ctx.hear_ms(50)
    await ctx.send("asr_finalize", finalize_id="busy")
    for words in ("one", "one two", "one two three", "one two three four"):
        await asyncio.sleep(0.1)
        await blaze.send({"type": "transcript.text.partial", "text": words})
    await ctx.assert_none("asr_finalize_end", wait=0.05)
    await blaze.send(
        {"type": "transcript.text.done", "text": "one two three four"}
    )
    end = await ctx.payload("asr_finalize_end")
    assert end["finalize_id"] == "busy"
    finals_then_end = [
        payload.get("text", name)
        for name, payload in ctx.received
        if name == "asr_finalize_end"
        or (name == "asr_result" and payload["final"])
    ]
    assert finals_then_end == ["one two three four", "asr_finalize_end"]


def _hold_ready(server: MockBlazeSTT) -> None:
    server.send_ready = False


@case(props(), prepare=_hold_ready)
async def test_audio_kept_while_connecting_lends_results_its_session_id(
    ctx: Session, blaze: MockBlazeSTT
):
    await ctx.states("connecting")
    await blaze.wait_for(lambda: blaze.accepted == 1)
    early = await ctx.hear_ms(40, session="early-session")
    await blaze.send({"type": "session.created", "session": {}})
    await ctx.states("connected")
    await blaze.wait_for(lambda: blaze.audio(1) == early)
    await blaze.send({"type": "transcript.text.done", "text": "hello"})
    result = await ctx.payload("asr_result")
    assert result["metadata"]["session_id"] == "early-session"


@case(props(finalize_timeout_ms=3000), prepare=_hold_ready)
async def test_a_finalize_while_connecting_commits_after_the_kept_audio(
    ctx: Session, blaze: MockBlazeSTT
):
    await ctx.states("connecting")
    await blaze.wait_for(lambda: blaze.accepted == 1)
    kept = await ctx.hear_ms(40)
    await ctx.send("asr_finalize", finalize_id="early")
    await asyncio.sleep(0.05)  # room for a premature commit to go out
    await blaze.send({"type": "session.created", "session": {}})
    end = await ctx.payload("asr_finalize_end")
    assert end["finalize_id"] == "early"
    kinds = [kind for _, kind, _ in blaze.events]
    commit_at = kinds.index("text")
    assert blaze.events[commit_at][2] == {"type": "input_audio.commit"}
    before = b"".join(p for _, k, p in blaze.events[:commit_at] if k == "audio")
    assert before == kept


@case(props())
async def test_two_finalize_cycles_in_one_session(
    ctx: Session, blaze: MockBlazeSTT
):
    await ctx.connected()
    for turn in ("one", "two"):
        blaze.commit_replies = [
            [
                {
                    "type": "transcript.text.done",
                    "text": turn,
                    "start_ms": 0,
                    "end_ms": 10,
                }
            ]
        ]
        await ctx.hear_ms(100)
        await ctx.send("asr_finalize", finalize_id=f"f-{turn}")
        result = await ctx.payload("asr_result")
        end = await ctx.payload("asr_finalize_end")
        assert (result["text"], end["finalize_id"]) == (turn, f"f-{turn}")
    assert blaze.accepted == 1


@case(props(finalize_timeout_ms=5000))
async def test_a_close_ends_the_pending_finalize_once_and_reconnects(
    ctx: Session, blaze: MockBlazeSTT
):
    await ctx.connected()
    blaze.answer_commits = False
    await ctx.hear_ms(50)
    await ctx.send("asr_finalize", finalize_id="cut")
    await blaze.wait_for(
        lambda: {"type": "input_audio.commit"} in blaze.texts()
    )
    await blaze.close(1011, "upstream gone")
    end = await ctx.payload("asr_finalize_end")
    assert end["finalize_id"] == "cut"
    error = await ctx.payload("error")
    assert error["code"] == 1000
    await ctx.states("disconnected", "connecting", "connected")
    await ctx.assert_none("asr_finalize_end")


# ---------- connection, errors and reconnect ----------


@case(props())
async def test_connection_status_reports_vendor_metadata_without_the_key(
    ctx: Session, blaze: MockBlazeSTT
):
    change = await ctx.payload("connection_status_changed")
    metadata = change["metadata"]["vendor_metadata"]
    assert metadata["model"] == "blaze-stt-1.5-realtime"
    assert metadata["url"] == blaze.url
    assert KEY not in str(ctx.received)


@case(props())
async def test_connect_delay_is_reported_once_connected(
    ctx: Session, blaze: MockBlazeSTT
):
    await ctx.connected()
    metrics = await ctx.payload("metrics")
    assert metrics["metrics"]["connect_delay"] >= 0


@case(props())
async def test_a_normal_close_reconnects_without_an_error(
    ctx: Session, blaze: MockBlazeSTT
):
    await ctx.connected()
    await blaze.close(1000, "bye")
    await ctx.states("disconnected", "connecting", "connected")
    await ctx.assert_none("error")


def _prepare_auth_failure(server: MockBlazeSTT) -> None:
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


@case(props(), prepare=_prepare_auth_failure)
async def test_a_rejected_key_is_one_fatal_error_and_no_retry(
    ctx: Session, blaze: MockBlazeSTT
):
    error = await ctx.payload("error")
    assert error["code"] == -1000
    assert error["vendor_info"] == {
        "vendor": "blaze",
        "code": "failed_authentication",
        "message": "Authentication failed",
    }
    await ctx.states("connecting", "disconnected")
    await ctx.assert_none("error", wait=0.2)
    assert len(blaze.requests) == 1


@case(props(), prepare=lambda s: setattr(s, "rejections", [401]))
async def test_an_http_401_upgrade_is_fatal(ctx: Session, blaze: MockBlazeSTT):
    error = await ctx.payload("error")
    assert (error["code"], error["vendor_info"]["code"]) == (-1000, "401")
    await ctx.states("connecting", "disconnected")
    await ctx.assert_none("connection_status_changed", wait=0.2)
    assert len(blaze.requests) == 1


@case(props())
async def test_a_service_error_is_non_fatal_and_keeps_the_session(
    ctx: Session, blaze: MockBlazeSTT
):
    await ctx.connected()
    await blaze.send(
        {
            "type": "error",
            "error": {
                "message": "Something went wrong.",
                "type": "api_error",
                "code": "upstream_error",
            },
        }
    )
    error = await ctx.payload("error")
    assert error["code"] == 1000
    assert error["vendor_info"]["code"] == "upstream_error"
    sent = await ctx.hear_ms(30)
    await blaze.wait_for(lambda: blaze.audio() == sent)
    assert blaze.accepted == 1


def _prepare_flaky(server: MockBlazeSTT) -> None:
    server.rejections = [503, 503, 503]


@case(props(), prepare=_prepare_flaky)
async def test_retries_continue_without_a_fatal_error_by_default(
    ctx: Session, blaze: MockBlazeSTT
):
    for _ in range(3):
        error = await ctx.payload("error")
        assert (error["code"], error["vendor_info"]["code"]) == (1000, "503")
    await blaze.wait_for(lambda: blaze.accepted == 1, timeout=1.0)
    changes = [
        p["current"]
        for n, p in ctx.received
        if n == "connection_status_changed"
    ]
    await ctx.payload("metrics", timeout=1.0)
    assert changes[-1] == "connected" or "connected" in [
        p["current"]
        for n, p in ctx.received
        if n == "connection_status_changed"
    ]
    assert not [e for e in ctx.unread("error") if e["code"] == -1000]


@case(props(reconnect_max_attempts=2), prepare=_prepare_flaky)
async def test_a_retry_ceiling_ends_in_one_fatal_error(
    ctx: Session, blaze: MockBlazeSTT
):
    codes = [
        (await ctx.payload("error", timeout=1.0))["code"] for _ in range(4)
    ]
    assert codes == [1000, 1000, 1000, -1000]
    await ctx.assert_none("error", wait=0.2)
    assert blaze.accepted == 0


@case(props(reconnect_max_attempts=2))
async def test_the_retry_count_restarts_after_each_session(
    ctx: Session, blaze: MockBlazeSTT
):
    await ctx.connected()
    for _ in range(3):
        blaze.rejections = [503]
        await blaze.close(1011, "restart")
        await ctx.states("disconnected", "connecting")
        await ctx.states("disconnected", "connecting", "connected", timeout=1.0)
    assert not [e for e in ctx.unread("error") if e["code"] == -1000]


@case(props(reconnect_delay_ms=60))
async def test_audio_from_an_outage_arrives_complete_and_in_order(
    ctx: Session, blaze: MockBlazeSTT
):
    await ctx.connected()
    first = await ctx.hear_ms(30, value=1)
    await blaze.wait_for(lambda: blaze.audio(1) == first)
    await blaze.close(1001, "going away")
    await ctx.states("disconnected")
    during = await ctx.hear_ms(40, value=2)
    await ctx.states("connecting", "connected", timeout=1.0)
    # Sent on reconnect, before any further speech arrives.
    await blaze.wait_for(lambda: blaze.audio(2) == during)
    after = await ctx.hear_ms(20, value=3)
    await blaze.wait_for(lambda: blaze.audio(2) == during + after)


@case(props(reconnect_delay_ms=10))
async def test_results_after_a_reconnect_stay_on_the_user_timeline(
    ctx: Session, blaze: MockBlazeSTT
):
    await ctx.connected()
    await ctx.hear_ms(500)
    await blaze.wait_for(lambda: len(blaze.audio(1)) == len(pcm(500)))
    await blaze.close(1000)
    await ctx.states("disconnected", "connecting", "connected")
    await ctx.hear_ms(200)
    await blaze.wait_for(lambda: len(blaze.audio(2)) == len(pcm(200)))
    await blaze.send(
        {
            "type": "transcript.text.done",
            "text": "Lại",
            "start_ms": 100,
            "end_ms": 150,
        }
    )
    result = await ctx.payload("asr_result")
    assert (result["start_ms"], result["duration_ms"]) == (600, 50)


@case(props())
async def test_a_dropped_socket_is_a_non_fatal_error_and_reconnects(
    ctx: Session, blaze: MockBlazeSTT
):
    await ctx.connected()
    await blaze.drop()
    error = await ctx.payload("error", timeout=2.0)
    assert error["code"] == 1000
    await ctx.states("disconnected", "connecting", "connected", timeout=2.0)


@case(props(), prepare=lambda s: setattr(s, "on_open", [[]]))
async def _no_session_created_scenario(ctx: Session, blaze: MockBlazeSTT):
    # The first socket upgrades but never sends session.created.
    await ctx.states("connecting")
    error = await ctx.payload("error", timeout=2.0)
    assert error["code"] == 1000  # non-fatal
    await ctx.states("disconnected", "connecting", "connected", timeout=2.0)
    assert len(blaze.requests) == 2


def test_no_session_created_is_a_non_fatal_error_and_reconnects() -> None:
    with patch("blaze_stt_python.connection.SESSION_CREATED_TIMEOUT_S", 0.3):
        _no_session_created_scenario()


# ---------- dump ----------

DUMP_ONLY_DIR = tempfile.mkdtemp(prefix="blaze_stt_dump_only_")


@case(props(dump=True, dump_path=DUMP_ONLY_DIR))
async def _dump_scenario(ctx: Session, blaze: MockBlazeSTT):
    await ctx.connected()
    sent = await ctx.hear_ms(120, value=7)
    await blaze.wait_for(lambda: blaze.audio() == sent)
    await ctx.send("asr_finalize", finalize_id="d")
    await ctx.payload("asr_finalize_end")


def test_dump_holds_exactly_the_audio_sent() -> None:
    _dump_scenario()
    with open(os.path.join(DUMP_ONLY_DIR, "blaze_stt_in.pcm"), "rb") as f:
        assert f.read() == pcm(120, value=7)
