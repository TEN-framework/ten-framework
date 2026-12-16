#
# This file is part of TEN Framework, an open source project.
# Licensed under the Apache License, Version 2.0.
# See the LICENSE file for more information.
#
import asyncio
import time
from unittest.mock import MagicMock

import pytest

from .. import shisa_tts
from ..config import ShisaTTSConfig
from ..shisa_tts import (
    EVENT_TTS_END,
    EVENT_TTS_ERROR,
    EVENT_TTS_RESPONSE,
    EVENT_TTS_TTFB_METRIC,
    ShisaTTSClient,
    ShisaTTSError,
    split_text,
)
from .mock_server import MockShisaTTSServer, Speak


def make_client(url: str, statuses=None, **params) -> ShisaTTSClient:
    config = ShisaTTSConfig(url=url, params={"api_key": "shsk:test", **params})
    config.update_params()
    config.validate_config()

    async def on_status(status, code, message):
        if statuses is not None:
            statuses.append(status)

    return ShisaTTSClient(config, MagicMock(), on_status=on_status)


async def collect(client: ShisaTTSClient, text: str):
    return [(payload, event) async for payload, event in client.get(text)]


def audio_of(events) -> bytes:
    return b"".join(p for p, e in events if e == EVENT_TTS_RESPONSE)


def kinds(events) -> list[int]:
    return [event for _, event in events]


def test_split_text_respects_the_limit_and_sentences():
    assert split_text("   ") == []
    assert split_text("short") == ["short"]
    pieces = split_text("一文目です。二文目です。三文目です。", limit=8)
    assert pieces == ["一文目です。", "二文目です。", "三文目です。"]
    long_words = " ".join(["word"] * 50)
    assert all(len(p) <= 20 for p in split_text(long_words, limit=20))
    assert all(len(p) <= 7 for p in split_text("x" * 30, limit=7))


def test_handshake_configures_the_session_and_reports_connected():
    async def run(server):
        statuses = []
        client = make_client(server.url, statuses, voice_id="voice-1")
        await client.start()
        await client.stop()
        return statuses

    with MockShisaTTSServer() as server:
        statuses = asyncio.run(run(server))
    assert statuses[:2] == ["connecting", "connected"]
    assert server.headers[0]["authorization"] == "Bearer shsk:test"
    assert server.received[0] == {
        "type": "session.update",
        "id": "cfg",
        "session": {
            "voice_id": "voice-1",
            "format": "pcm",
            "audio_transport": "binary",
        },
    }


def test_streams_aligned_pcm_then_ends_after_usage():
    async def run(server):
        client = make_client(server.url)
        await client.start()
        events = await collect(client, "こんにちは")
        await client.stop()
        return events

    with MockShisaTTSServer() as server:
        server.speaks.append(
            Speak(chunks=[b"\x01", b"\x02\x03\x04", b"\x05\x06"])
        )
        events = asyncio.run(run(server))
    assert audio_of(events) == b"\x01\x02\x03\x04\x05\x06"
    assert all(len(p) % 2 == 0 for p, e in events if e == EVENT_TTS_RESPONSE)
    assert kinds(events).count(EVENT_TTS_TTFB_METRIC) == 1
    assert kinds(events)[-1] == EVENT_TTS_END
    assert server.speak_texts() == ["こんにちは"]


def test_override_rate_is_requested_and_mismatch_is_fatal():
    async def run(server):
        client = make_client(server.url, sample_rate=16000)
        with pytest.raises(ShisaTTSError) as info:
            await client.start()
        await client.stop()
        return info.value

    with MockShisaTTSServer() as server:
        server.created_sample_rate = 24000
        error = asyncio.run(run(server))
    assert server.received[0]["session"]["sample_rate"] == 16000
    assert error.fatal and error.code == "sample_rate_mismatch"


def test_backend_failure_waits_for_usage_then_reports_once():
    async def run(server):
        client = make_client(server.url)
        await client.start()
        first = await collect(client, "one")
        second = await collect(client, "two")
        await client.stop()
        return first, second

    with MockShisaTTSServer() as server:
        server.speaks.extend([Speak(backend_failed=True), Speak()])
        first, second = asyncio.run(run(server))
    assert kinds(first).count(EVENT_TTS_ERROR) == 1
    assert first[-1][1] == EVENT_TTS_ERROR
    assert first[-1][0].code == "backend_request_failed"
    assert not first[-1][0].fatal
    assert kinds(second)[-1] == EVENT_TTS_END
    assert server.overlapping_speaks == 0
    assert server.sessions == 1


@pytest.mark.parametrize(
    "code,fatal",
    [
        ("rate_limited", False),
        ("backend_unavailable", False),
        ("service_access_denied", True),
        ("model_not_in_plan", True),
        ("insufficient_balance", True),
        ("free_allowance_exhausted", True),
    ],
)
def test_speak_errors_are_classified(code, fatal):
    async def run(server):
        client = make_client(server.url)
        await client.start()
        events = await collect(client, "hi")
        await client.stop()
        return events

    with MockShisaTTSServer() as server:
        server.speaks.append(Speak(error=code))
        events = asyncio.run(run(server))
    error = events[-1][0]
    assert events[-1][1] == EVENT_TTS_ERROR
    assert error.code == code and error.fatal is fatal
    assert "shsk:test" not in error.message


def test_plan_error_mid_session_latches_and_stops_reconnect():
    async def run(server):
        client = make_client(server.url)
        await client.start()
        first = await collect(client, "hi")
        # The session drops; a latched client must not reopen it.
        await client._ws.close()
        await asyncio.sleep(1.0)
        second = await collect(client, "again")
        await client.stop()
        return first, second

    with MockShisaTTSServer() as server:
        server.speaks.append(
            Speak(error="model_not_in_plan", nested_error=True)
        )
        first, second = asyncio.run(run(server))
    error = first[-1][0]
    assert error.fatal and error.code == "model_not_in_plan"
    assert second[-1][1] == EVENT_TTS_ERROR
    assert second[-1][0].code == "model_not_in_plan"
    assert server.speak_texts() == ["hi"]
    assert server.sessions == 1


@pytest.mark.parametrize(
    "status,code",
    [
        (401, "invalid_token"),
        (403, "invalid_token"),
        (402, "insufficient_balance"),
        (403, "model_not_in_plan"),
        # Funding exhaustion is a 429 but must not be retried.
        (429, "free_allowance_exhausted"),
    ],
)
def test_rejected_upgrade_is_fatal_and_not_retried(status, code):
    async def run(server):
        statuses = []
        client = make_client(server.url, statuses)
        with pytest.raises(ShisaTTSError) as info:
            await client.start()
        await asyncio.sleep(0.2)
        with pytest.raises(ShisaTTSError):
            await collect_raise(client)
        await client.stop()
        return info.value, statuses

    async def collect_raise(client):
        events = await collect(client, "hi")
        raise events[-1][0]

    with MockShisaTTSServer() as server:
        server.reject_status = status
        server.reject_code = code
        error, statuses = asyncio.run(run(server))
    assert error.fatal and error.code == code
    assert len(server.headers) == 1
    assert statuses == ["connecting", "disconnected"]


def test_unknown_voice_at_session_update_is_fatal():
    async def run(server):
        client = make_client(server.url)
        with pytest.raises(ShisaTTSError) as info:
            await client.start()
        await client.stop()
        return info.value

    with MockShisaTTSServer() as server:
        server.session_error = "unknown_voice_id"
        error = asyncio.run(run(server))
    assert error.fatal and error.code == "unknown_voice_id"


def test_stalled_handshake_hits_one_deadline(monkeypatch):
    monkeypatch.setattr(shisa_tts, "HANDSHAKE_TIMEOUT", 0.3)

    async def run(server):
        client = make_client(server.url)
        start = time.monotonic()
        await client.start()  # non-fatal: schedules a background retry
        elapsed = time.monotonic() - start
        await client.stop()
        return elapsed

    with MockShisaTTSServer() as server:
        server.stall_handshake = True
        assert asyncio.run(run(server)) < 1.0


def test_close_before_audio_is_resent_once_on_a_new_session():
    async def run(server):
        client = make_client(server.url)
        await client.start()
        events = await collect(client, "retry me")
        await client.stop()
        return events

    with MockShisaTTSServer() as server:
        server.speaks.extend([Speak(close_before_audio=True), Speak()])
        events = asyncio.run(run(server))
    assert kinds(events)[-1] == EVENT_TTS_END
    assert server.speak_texts() == ["retry me", "retry me"]
    assert server.sessions == 2


def test_close_after_audio_is_an_error_without_resend():
    async def run(server):
        client = make_client(server.url)
        await client.start()
        events = await collect(client, "partial")
        await client.stop()
        return events

    with MockShisaTTSServer() as server:
        server.speaks.append(Speak(close_after_audio=True))
        events = asyncio.run(run(server))
    assert EVENT_TTS_RESPONSE in kinds(events)
    assert events[-1][1] == EVENT_TTS_ERROR
    assert EVENT_TTS_END not in kinds(events)
    assert server.speak_texts() == ["partial"]


def test_cancel_drops_late_audio_and_next_request_uses_a_fresh_session():
    async def run(server):
        client = make_client(server.url)
        await client.start()
        events = []
        async for payload, event in client.get("long"):
            events.append((payload, event))
            if event == EVENT_TTS_RESPONSE:
                await client.cancel()
        after = await collect(client, "next")
        await client.stop()
        return events, after

    with MockShisaTTSServer() as server:
        server.speaks.extend(
            [Speak(chunks=[b"\x01\x02"] * 20, chunk_delay_s=0.05), Speak()]
        )
        events, after = asyncio.run(run(server))
    assert kinds(events).count(EVENT_TTS_RESPONSE) == 1
    assert EVENT_TTS_END not in kinds(events)
    assert kinds(after)[-1] == EVENT_TTS_END
    assert server.sessions == 2


def test_long_text_is_split_into_sequential_speaks(monkeypatch):
    monkeypatch.setattr(shisa_tts, "MAX_TEXT_CHARS", 10)
    monkeypatch.setattr(
        shisa_tts,
        "split_text",
        lambda text, limit=10: split_text(text, limit=10),
    )

    async def run(server):
        client = make_client(server.url)
        await client.start()
        events = await collect(client, "一二三四五。六七八九十。終わり。")
        await client.stop()
        return events

    with MockShisaTTSServer() as server:
        events = asyncio.run(run(server))
    assert server.speak_texts() == ["一二三四五。", "六七八九十。終わり。"]
    assert server.overlapping_speaks == 0
    assert kinds(events).count(EVENT_TTS_TTFB_METRIC) == 1
    assert kinds(events)[-1] == EVENT_TTS_END


def test_server_close_while_idle_reconnects_in_background():
    async def run(server):
        statuses = []
        client = make_client(server.url, statuses)
        await client.start()
        # Close the session from the client side as if the server dropped it.
        await client._ws.close()  # pylint: disable=protected-access
        for _ in range(50):
            if statuses.count("connected") == 2:
                break
            await asyncio.sleep(0.05)
        events = await collect(client, "after reconnect")
        await client.stop()
        return statuses, events

    with MockShisaTTSServer() as server:
        statuses, events = asyncio.run(run(server))
    assert statuses[:5] == [
        "connecting",
        "connected",
        "disconnected",
        "connecting",
        "connected",
    ]
    assert kinds(events)[-1] == EVENT_TTS_END
