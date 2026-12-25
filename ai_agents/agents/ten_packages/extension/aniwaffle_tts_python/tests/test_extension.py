"""The extension in TEN's TTS base class against a local Aniwaffle server."""

import asyncio
import json
import os
from types import SimpleNamespace

import pytest

from aniwaffle_tts_python import aniwaffle_tts, extension
from harness import (
    API_KEY,
    ERROR,
    FATAL,
    INTERRUPTED,
    NON_FATAL,
    REQUEST_END,
    FakeAniwaffle,
    Harness,
    audio_event,
    failing,
    pcm_for,
    refusal,
    speak,
    until,
)

pytestmark = pytest.mark.asyncio


@pytest.fixture(autouse=True)
def fast_retries(monkeypatch):
    monkeypatch.setattr(aniwaffle_tts, "backoff_delay", lambda *_: 0.01)


async def hold(connection):
    """Send some audio, then neither finish nor close."""
    await connection.receive_until("flush")
    await connection.send(audio_event(pcm_for("held")))
    await connection.socket.wait_closed()


def replies(*events):
    """A script that sends events once the text has ended."""

    async def script(connection):
        await connection.receive_until("stop")
        await connection.send(*events)
        await connection.socket.wait_closed()

    return script


# --- requests ---------------------------------------------------------------


@pytest.mark.parametrize("rate", [24000, 44100, 48000])
async def test_request_events_format_and_exact_duration(rate):
    async with FakeAniwaffle() as server:
        async with Harness(server, params={"sample_rate": rate}) as tts:
            await tts.say("Hello there.")
            (end,) = await tts.ended()
            assert tts.order() == [
                "tts_audio_start:r1",
                "pcm_frame",
                "tts_audio_end:r1",
            ]
            expected = pcm_for("Hello there.")
            assert tts.pcm() == expected
            for frame in tts.env.named("pcm_frame"):
                assert frame["rate"] == rate
                assert frame["channels"] == 1 and frame["width"] == 2
            assert end["request_total_audio_duration_ms"] == (
                len(expected) * 1000 // (rate * 2)
            )
            assert end["reason"] == REQUEST_END
            assert len(tts.metrics("ttfb")) == 1
            connection = server.connections[0]
            assert connection.headers["Authorization"] == f"Bearer {API_KEY}"
            assert connection.events[0] == {
                "event": "start",
                "request": {
                    "model": "waffle:0.1-flash-preview",
                    "voice_id": "builtin_voice_068",
                    "output_format": f"pcm_{rate}",
                },
            }


async def test_client_name_is_sent_when_connecting(monkeypatch):
    # The local server stands in for aniwaffle.com.
    monkeypatch.setattr(
        "aniwaffle_tts_python.config._is_aniwaffle", lambda _: True
    )
    async with FakeAniwaffle() as server, Harness(server) as tts:
        await tts.say("Hi.")
        await tts.ended()
        headers = server.connections[0].headers
        assert headers["X-Aniwaffle-Client"] == "ten/0.1.0"


async def test_connection_is_ready_before_the_first_text():
    async with FakeAniwaffle() as server, Harness(server) as tts:
        await tts.env.wait_for("connection_status_changed", 2)
        assert server.handshakes == 1
        await tts.say("Hi.")
        # The used connection is replaced for the next request.
        events = await tts.env.wait_for("connection_status_changed", 5)
        assert [e["current"] for e in events] == [
            "connecting",
            "connected",
            "disconnected",
            "connecting",
            "connected",
        ]
        assert events[2]["code"] == 0


async def test_appended_text_is_one_request_and_speaks_before_the_end():
    async with FakeAniwaffle() as server, Harness(server) as tts:
        await tts.say("<think>Hm.</think>First one. ", end=False)
        await tts.env.wait_for("pcm_frame")
        assert not tts.env.named("tts_audio_end")
        await tts.say("Second one.", end=False)
        await tts.say("", end=True)
        (end,) = await tts.ended()
        assert tts.pcm() == pcm_for("First one. ") + pcm_for("Second one.")
        assert end["request_total_audio_duration_ms"] == 220
        assert len(tts.env.named("tts_audio_start")) == 1
        assert [e["event"] for e in server.connections[0].events] == [
            *("start", "text", "flush", "text", "flush", "stop")
        ]


async def test_interleaved_and_late_requests_keep_their_own_audio():
    async with FakeAniwaffle() as server, Harness(server) as tts:
        await tts.say("aaaa", "r1", end=False)
        await tts.say("b", "r2", end=False)
        await tts.say("bb", "r2")
        await tts.say("cccccc", "r1")
        first, second = await tts.ended(2)
        assert (first["request_id"], second["request_id"]) == ("r1", "r2")
        assert first["request_total_audio_duration_ms"] == 100
        assert second["request_total_audio_duration_ms"] == 30
        audio = b"".join(map(pcm_for, ("aaaa", "cccccc", "b", "bb")))
        assert tts.pcm() == audio
        # Text that comes after its request has ended.
        await tts.say("late", "r2")
        await tts.say("dd", "r3")
        ends = await tts.ended(3)
        assert ends[2]["request_id"] == "r3"
        assert tts.pcm() == audio + pcm_for("dd")
        # An old ID after another request is a request of its own.
        await tts.say("e", "r1")
        await tts.say("ff", "r4")
        ends = await tts.ended(5)
        assert [e["request_id"] for e in ends[3:]] == ["r1", "r4"]
        assert ends[3]["request_total_audio_duration_ms"] == 10


async def test_many_requests_complete_in_order_without_leftovers():
    async with FakeAniwaffle() as server, Harness(server) as tts:
        for index in range(30):
            await tts.say(f"word {index}", f"r{index}")
        ends = await tts.ended(30)
        assert [e["request_id"] for e in ends] == [f"r{i}" for i in range(30)]
        assert len(tts.metrics("ttfb")) == 30
        usage = await asyncio.wait_for(wait_usage(tts, 30), 5)
        assert usage == [len(f"word {i}") for i in range(30)]
        assert tts.metrics("recv_audio_duration")[0] == 60
        await tts.extension.cancel_tts()
        assert len(tts.env.named("tts_audio_end")) == 30


async def wait_usage(tts, count):
    while len(tts.metrics("output_characters")) < count:
        await asyncio.sleep(0.01)
    return tts.metrics("output_characters")


@pytest.mark.parametrize("text", ["", "  \n", "😊", "。", "<think>a"])
async def test_text_without_words_ends_without_a_vendor_request(text):
    async with FakeAniwaffle() as server, Harness(server) as tts:
        await tts.say(text)
        (end,) = await tts.ended()
        assert end["request_total_audio_duration_ms"] == 0
        assert end["request_event_interval_ms"] == 0
        assert not tts.env.named("error")
        await tts.say("Hi.", "r2")
        await tts.ended(2)
        assert server.connections[0].texts == ["Hi."]


async def test_text_over_the_limit_uses_several_vendor_requests():
    one, two = "a" * 60 + ". ", "b" * 60 + "."
    async with FakeAniwaffle() as server:
        async with Harness(server, params={"max_request_chars": 100}) as tts:
            await tts.say(one, end=False)
            await tts.say(f"<happy>{two} {two}</happy>")
            (end,) = await tts.ended()
            sent = [c.texts for c in server.connections if c.texts]
            assert sent == [
                [one],
                [f"<happy>{two}</happy>"],
                [f"<happy> {two}</happy>"],
            ]
            assert tts.pcm() == b"".join(pcm_for(t) for (t,) in sent)
            assert end["request_total_audio_duration_ms"] == (
                10 * sum(len(t) for (t,) in sent)
            )
            assert len(tts.env.named("tts_audio_start")) == 1
            assert len(tts.metrics("ttfb")) == 1


# --- audio ------------------------------------------------------------------


async def test_samples_split_between_audio_events_are_joined():
    pcm = bytes(range(200)) * 1200
    parts = (pcm[:1], b"", pcm[1:334], pcm[334:335], pcm[335:])
    script = replies(*map(audio_event, parts), {"event": "finish"})
    async with FakeAniwaffle(script) as server, Harness(server) as tts:
        await tts.say("Hi.")
        (end,) = await tts.ended()
        assert tts.pcm() == pcm
        assert all(len(f["pcm"]) % 2 == 0 for f in tts.env.named("pcm_frame"))
        assert end["request_total_audio_duration_ms"] == 5000


async def test_stereo_audio_is_labelled_stereo():
    script = replies(
        audio_event(b"\1\0" * 4800, channels=2), {"event": "finish"}
    )
    async with FakeAniwaffle(script) as server, Harness(server) as tts:
        await tts.say("Hi.")
        (end,) = await tts.ended()
        assert tts.env.named("pcm_frame")[0]["channels"] == 2
        assert end["request_total_audio_duration_ms"] == 100


PLAYED = audio_event(b"\1\0")


@pytest.mark.parametrize(
    "events",
    [
        [audio_event(b"\1\0", rate=48000)],
        [PLAYED, audio_event(b"\2\0", rate=48000)],
        [PLAYED, audio_event(b"\2\0\2\0", channels=2)],
        [audio_event(b"\1\0", channels=7)],
        [{"event": "audio", "format": "pcm_24000", "audio": "not base64"}],
        [{"event": "audio", "format": "pcm_24000"}],
        [PLAYED, audio_event(b"\1"), {"event": "finish"}],
        [{"event": "error", "detail": "x" * 70_000}],
        [["not an object"]],
    ],
)
async def test_unexpected_messages_are_an_error_and_are_not_played(events):
    async def script(connection):
        await connection.receive_until("stop")
        for event in events:
            await connection.socket.send(json.dumps(event))
        await connection.socket.wait_closed()

    async with FakeAniwaffle(script) as server, Harness(server) as tts:
        await tts.say("Hi.")
        (end,) = await tts.ended()
        assert end["reason"] == ERROR
        assert tts.pcm() == (b"\1\0" if events[0] is PLAYED else b"")
        (error,) = tts.env.named("error")
        assert error["code"] == NON_FATAL
        assert error["vendor_info"]["code"] == "unexpected_message"


# --- accounting -------------------------------------------------------------


@pytest.mark.parametrize("outcome", [REQUEST_END, ERROR, INTERRUPTED])
async def test_interval_runs_from_audio_start_to_audio_end(
    monkeypatch, outcome
):
    clock = SimpleNamespace(now=100.0)
    monkeypatch.setattr(
        extension, "time", SimpleNamespace(monotonic=lambda: clock.now)
    )
    release = asyncio.Event()

    async def script(connection):
        await connection.receive_until("stop")
        await connection.send(audio_event(b"\1\0" * 2400))
        await release.wait()
        last = {"event": "error", "code": "provider_error"}
        await connection.send(
            {"event": "finish"} if outcome == REQUEST_END else last
        )

    async with FakeAniwaffle(script) as server, Harness(server) as tts:
        await tts.say("Hi.")
        clock.now += 5  # vendor latency is not part of the interval
        await tts.env.wait_for("pcm_frame")
        clock.now += 1.25
        if outcome == INTERRUPTED:
            await tts.flush()
        release.set()
        (end,) = await tts.ended()
        assert end["request_event_interval_ms"] == 1250
        assert end["request_total_audio_duration_ms"] == 100
        assert end["reason"] == outcome


async def test_interval_includes_the_time_ten_needs_for_the_start():
    async def slow(name, _event):
        if name == "tts_audio_start":
            await asyncio.sleep(0.2)

    async with FakeAniwaffle() as server, Harness(server) as tts:
        tts.env.after_send = slow
        await tts.say("Hi.")
        (end,) = await tts.ended()
        assert end["request_event_interval_ms"] >= 195


async def test_ttfb_is_measured_from_the_text_to_the_first_whole_sample():
    async def script(connection):
        await connection.receive_until("stop")
        await connection.send(audio_event(b""), audio_event(b"\1"))
        for part in (b"\0", b"\1\0" * 10):
            await asyncio.sleep(0.2)
            await connection.send(audio_event(part))
        await connection.send({"event": "finish"})

    async with FakeAniwaffle(script) as server, Harness(server) as tts:
        await tts.say("Hi.")
        await tts.ended()
        (ttfb,) = tts.metrics("ttfb")
        assert 195 <= ttfb < 390


@pytest.mark.parametrize(
    "script", [speak, failing("provider_error", after=pcm_for("part")), hold]
)
async def test_dumps_hold_exactly_the_emitted_audio(tmp_path, script):
    path = tmp_path / "dump"
    async with FakeAniwaffle(script) as server:
        async with Harness(server, dump=True, dump_path=str(path)) as tts:
            await tts.say("Hello.", "a/../b" + "c" * 300)
            await tts.env.wait_for("pcm_frame")
            if script is hold:
                await tts.flush()
            await tts.ended()
            (file,) = path.iterdir()
            assert file.read_bytes() == tts.pcm() != b""
            # IDs that look the same in a file name keep their own files.
            await tts.say("One.", "a/b")
            await tts.say("Two.", "a_b")
            await tts.ended(3)
            assert len(list(path.iterdir())) == 3


async def test_no_dump_by_default(tmp_path):
    async with FakeAniwaffle() as server:
        async with Harness(server, dump_path=str(tmp_path)) as tts:
            await tts.say("Hello.")
            await tts.ended()
    assert not list(tmp_path.iterdir())


async def test_a_dump_that_cannot_be_written_switches_itself_off(tmp_path):
    (tmp_path / "file").write_text("")
    path = str(tmp_path / "file" / "dump")
    async with FakeAniwaffle() as server:
        async with Harness(server, dump=True, dump_path=path) as tts:
            await tts.say("One.", "r1")
            await tts.say("Two.", "r2")
            ends = await tts.ended(2)
            assert [e["reason"] for e in ends] == [REQUEST_END, REQUEST_END]
            assert str(tts.env.logs).count("dump switched off") == 1


async def test_audio_that_ten_refuses_ends_the_request(monkeypatch):
    async with FakeAniwaffle(hold) as server, Harness(server) as tts:
        send, tts.env.send_data = tts.env.send_data, None

        async def refuse_start(data, *_):
            if data.get_name() == "tts_audio_start" and not refused:
                refused.append(1)
                raise RuntimeError("closed")
            await send(data)

        refused = []
        tts.env.send_data = refuse_start
        await tts.say("One.", "r1")
        await tts.say("Two.", "r2")
        ends = await tts.ended(2)
        assert [e["reason"] for e in ends] == [ERROR, REQUEST_END]
        (error,) = tts.env.named("error")
        assert error["vendor_info"]["code"] == "output_failed"
        await asyncio.wait_for(server.connections[0].closed.wait(), 2)


# --- flush ------------------------------------------------------------------


async def test_flush_stops_the_vendor_and_the_next_request_works():
    async with FakeAniwaffle(hold) as server, Harness(server) as tts:
        await tts.say("Long text.", "r1", end=False)
        await tts.env.wait_for("pcm_frame")
        await tts.say("queued", "r2")
        await tts.flush()
        assert tts.order() == [
            "tts_audio_start:r1",
            "pcm_frame",
            "tts_audio_end:r1",
            "tts_flush_end",
        ]
        (end,) = tts.env.named("tts_audio_end")
        assert end["reason"] == INTERRUPTED
        assert end["request_total_audio_duration_ms"] == 40
        # The vendor sees the connection close, so generation stops.
        await asyncio.wait_for(server.connections[0].closed.wait(), 2)
        await tts.say("late text of r1", "r1")
        await tts.say("Next.", "r3")
        ends = await tts.ended(2)
        assert ends[1]["request_id"] == "r3"
        assert tts.pcm() == pcm_for("held") + pcm_for("Next.")
        assert not tts.env.named("error")


@pytest.mark.parametrize("delay", [0, 0.001, 0.002, 0.005, 0.01, 0.05])
async def test_flush_at_any_moment_ends_the_request_at_most_once(delay):
    async with FakeAniwaffle(refusals=[refusal(503)]) as server:
        async with Harness(server) as tts:
            await tts.say("Hello.")
            await asyncio.sleep(delay)
            await asyncio.wait_for(tts.flush(), 2)
            await tts.say("Next.", "r2")
            await until(lambda: "tts_audio_end:r2" in tts.order())
            assert tts.order().count("tts_audio_end:r1") <= 1
            assert tts.order()[-3:] == [
                "tts_audio_start:r2",
                "pcm_frame",
                "tts_audio_end:r2",
            ]
            assert not tts.env.named("error")


async def test_flush_while_ten_takes_no_audio(monkeypatch):
    monkeypatch.setattr(extension, "FLUSH_TIMEOUT_SEC", 0.1)
    async with FakeAniwaffle() as server, Harness(server) as tts:
        tts.env.audio_gate = asyncio.Event()
        await tts.say("Hello.")
        await tts.env.wait_for("tts_audio_start")
        await asyncio.wait_for(tts.flush(), 2)
        (end,) = tts.env.named("tts_audio_end")
        assert end["request_total_audio_duration_ms"] == 0
        assert tts.extension.request.player.done()
        tts.env.audio_gate.set()
        await tts.say("Next.", "r2")
        await tts.ended(2)
        assert tts.pcm() == pcm_for("Next.")


async def test_two_flushes_wait_for_the_same_end():
    async with FakeAniwaffle() as server, Harness(server) as tts:
        tts.env.audio_gate = asyncio.Event()
        await tts.say("speak.", "A", end=False)
        await tts.env.wait_for("tts_audio_start")
        flushes = [asyncio.create_task(tts.flush()) for _ in range(2)]
        await asyncio.sleep(0.02)
        following = asyncio.create_task(tts.say("new", "B"))
        await asyncio.sleep(0.02)
        assert tts.order() == ["tts_audio_start:A"]
        tts.env.audio_gate.set()
        await asyncio.wait_for(asyncio.gather(*flushes, following), 2)
        await tts.ended(2)
        order = [name for name in tts.order() if name != "tts_flush_end"]
        assert order == [
            *("tts_audio_start:A", "pcm_frame", "tts_audio_end:A"),
            *("tts_audio_start:B", "pcm_frame", "tts_audio_end:B"),
        ]
        assert tts.order()[3] == "tts_flush_end"
        assert len(tts.env.named("tts_flush_end")) == 2
        assert tts.pcm() == pcm_for("speak.") + pcm_for("new")
        end = tts.env.named("tts_audio_end")[0]
        assert end["request_total_audio_duration_ms"] == 60


@pytest.mark.parametrize("moment", ["tts_audio_start", "ttfb"])
async def test_no_audio_follows_a_flush_during_the_first_events(moment):
    reached, resume = asyncio.Event(), asyncio.Event()

    async def hold_here(name, event):
        if name == moment or moment in event.get("metrics", {}):
            reached.set()
            await resume.wait()

    async with FakeAniwaffle() as server, Harness(server) as tts:
        tts.env.after_send = hold_here
        await tts.say("Hello.")
        await asyncio.wait_for(reached.wait(), 2)
        flush = asyncio.create_task(tts.flush())
        await asyncio.sleep(0.02)
        resume.set()
        await asyncio.wait_for(flush, 2)
        assert tts.order() == [
            "tts_audio_start:r1",
            "tts_audio_end:r1",
            "tts_flush_end",
        ]
        assert len(tts.metrics("ttfb")) == (moment == "ttfb")


@pytest.mark.parametrize(
    "order",
    [
        ("A late", "A tail.", "B er."),
        ("B er.", "A late", "A tail."),
        # TEN puts "late" behind "tail": it waits while B is in progress.
        ("A late", "B er.", "A tail."),
    ],
)
async def test_late_text_of_an_interrupted_request_is_dropped(order):
    async with FakeAniwaffle() as server, Harness(server) as tts:
        await tts.say("old", "A", end=False)
        await tts.env.wait_for("pcm_frame")
        await tts.flush()
        await tts.say("new", "B", end=False)
        await tts.env.wait_for("tts_audio_start", 2)
        for part in order:
            await tts.say(part[2:], part[0], end=part.endswith("."))
        await tts.say("other", "C")
        await tts.ended(3)
        # After its last text the ID may be used again.
        await tts.say("again", "A")
        await tts.ended(4)
        sent = [c.texts for c in server.connections if c.texts]
        assert sent == [["old"], ["new", "er."], ["other"], ["again"]]
        assert tts.pcm() == b"".join(pcm_for(t) for ts in sent for t in ts)
        ends = tts.env.named("tts_audio_end")
        assert [e["request_id"] for e in ends] == ["A", "B", "C", "A"]
        assert len(tts.env.named("tts_audio_start")) == 4
        assert not tts.extension._unfinished


@pytest.mark.parametrize("turns", [0, 1])
@pytest.mark.parametrize("earlier", [False, True])
async def test_a_flush_before_the_request_has_started(earlier, turns):
    async with FakeAniwaffle() as server, Harness(server) as tts:
        if earlier:
            await tts.say("earlier", "P")
            await tts.ended()
            await until(lambda: tts.extension._processing_request_id is None)
        await tts.say("begin", "A", end=False)
        for _ in range(turns):
            await asyncio.sleep(0)
        await tts.flush()
        await tts.say("new", "B")
        await tts.say("late", "A")
        await tts.say("other", "C")
        await until(lambda: "tts_audio_end:C" in tts.order())
        sent = [c.texts for c in server.connections if c.texts]
        assert sent == [["earlier"]] * earlier + [["new"], ["other"]]
        assert "tts_audio_start:A" not in tts.order()


async def test_a_flush_also_covers_the_requests_that_wait():
    async with FakeAniwaffle() as server, Harness(server) as tts:
        await tts.say("old", "A", end=False)
        await tts.env.wait_for("pcm_frame")
        await tts.say("waits", "B", end=False)
        await until(lambda: "B" in tts.extension._pending_messages)
        await tts.flush()
        await tts.say("new", "C")
        await tts.say("late", "B")
        await tts.say("tail", "A")
        await tts.say("other", "D")
        await tts.ended(3)
        sent = [c.texts for c in server.connections if c.texts]
        assert sent == [["old"], ["new"], ["other"]]
        ends = tts.env.named("tts_audio_end")
        assert [e["request_id"] for e in ends] == ["A", "C", "D"]
        assert "tts_audio_start:B" not in tts.order()


@pytest.mark.parametrize("late", ["before the flush", "after it", "during B"])
async def test_a_failed_request_ends_at_once_and_its_rest_is_dropped(late):
    refusals = [refusal(503)] * 8
    async with FakeAniwaffle(refusals=refusals) as server:
        async with Harness(server) as tts:
            await tts.env.wait_for("error")
            await tts.say("First.", "A", end=False)
            (end,) = await tts.ended()
            assert (end["request_id"], end["reason"]) == ("A", ERROR)
            assert end["request_total_audio_duration_ms"] == 0
            assert end["metadata"]["turn_id"] == "A"
            await tts.say("Second.", "B", end=False)
            await tts.env.wait_for("pcm_frame")
            if late != "after it":
                await tts.say("old final", "A")
            if late == "during B":
                await tts.say("Third.", "B")
                await tts.ended(2)
            await tts.flush()
            if late == "after it":
                await tts.say("old final", "A")
            await tts.say("Next.", "C")
            await until(lambda: "tts_audio_end:C" in tts.order())
            ends = tts.env.named("tts_audio_end")
            reason_b = REQUEST_END if late == "during B" else INTERRUPTED
            assert [(e["request_id"], e["reason"]) for e in ends] == [
                ("A", ERROR),
                ("B", reason_b),
                ("C", REQUEST_END),
            ]
            texts_b = ["Second."] + ["Third."] * (late == "during B")
            sent = [c.texts for c in server.connections if c.texts]
            assert sent == [texts_b, ["Next."]]
            assert tts.pcm() == b"".join(pcm_for(t) for ts in sent for t in ts)


@pytest.mark.parametrize("new", [False, True])
async def test_queued_text_of_a_failed_request_is_dropped(new):
    refusals = [refusal(503)] * 8
    async with FakeAniwaffle(refusals=refusals) as server:
        async with Harness(server, params={"max_request_chars": 100}) as tts:
            await tts.env.wait_for("error")
            # Over the limit, so TEN's queue stands still until A fails.
            await tts.say("a" * 150, "A", end=False)
            await until(lambda: tts.extension.request is not None)
            if new:
                await tts.say("new. ", "B", end=False)
            await tts.say("late. ", "A", end=False)
            await tts.say("tail.", "A")
            assert not tts.env.named("tts_audio_end")
            await tts.ended()
            await tts.say("more.", "B")
            await tts.say("other", "C")
            await tts.ended(3)
            sent = [c.texts for c in server.connections if c.texts]
            assert sent == [["new. "] * new + ["more."], ["other"]]
            ends = tts.env.named("tts_audio_end")
            assert [e["request_id"] for e in ends] == ["A", "B", "C"]


async def test_failed_and_interrupted_requests_together():
    refusals = [refusal(503)] * 12
    async with FakeAniwaffle(refusals=refusals) as server:
        async with Harness(server) as tts:
            await tts.env.wait_for("error")
            for count, request_id in enumerate("AB", 1):
                await tts.say("lost", request_id, end=False)
                await tts.ended(count)
            await tts.say("cut", "C", end=False)
            await tts.env.wait_for("pcm_frame")
            await asyncio.gather(tts.flush(), tts.flush())
            for request_id in "BCA":
                await tts.say("late", request_id, end=False)
            await tts.say("new", "D", end=False)
            for request_id in "CAB":
                await tts.say("last", request_id)
            await tts.say("er", "D")
            await tts.ended(4)
            ends = tts.env.named("tts_audio_end")
            assert [(e["request_id"], e["reason"]) for e in ends] == [
                ("A", ERROR),
                ("B", ERROR),
                ("C", INTERRUPTED),
                ("D", REQUEST_END),
            ]
            sent = [c.texts for c in server.connections if c.texts]
            assert sent == [["cut"], ["new", "er"]]
            assert tts.order().count("tts_flush_end") == 2
            assert not tts.extension._unfinished


async def test_many_failures_without_a_flush_stay_bounded():
    async with FakeAniwaffle(refusals=[refusal(401)]) as server:
        async with Harness(server) as tts:
            await tts.env.wait_for("error")
            for index in range(101):
                await tts.say("a", f"r{index}", end=False)
            await tts.ended(101)
            expected = [f"r{index}" for index in range(85, 101)]
            assert list(tts.extension._unfinished) == expected
            assert list(tts.extension._failed) == expected
            assert len(tts.env.named("tts_audio_end")) == 101


async def test_requests_that_are_not_over_are_never_forgotten():
    async with FakeAniwaffle() as server, Harness(server) as tts:
        for index in range(20):
            await tts.say("a", f"r{index}", end=False)
        await tts.env.wait_for("pcm_frame")
        assert len(tts.extension._unfinished) == 20


async def test_the_id_of_a_failed_request_can_be_used_again():
    refusals = [refusal(503)] * 8
    async with FakeAniwaffle(refusals=refusals) as server:
        async with Harness(server) as tts:
            await tts.env.wait_for("error")
            await tts.say("lost", "A", end=False)
            await tts.ended()
            await tts.say("last", "A")
            await tts.say("other", "B")
            await tts.ended(2)
            await tts.say("again", "A")
            ends = await tts.ended(3)
            assert (ends[2]["request_id"], ends[2]["reason"]) == (
                "A",
                REQUEST_END,
            )
            assert tts.pcm() == pcm_for("other") + pcm_for("again")


async def test_text_that_arrives_while_a_flush_is_waiting():
    async with FakeAniwaffle() as server, Harness(server) as tts:
        tts.env.audio_gate = asyncio.Event()
        await tts.say("old", "A", end=False)
        await tts.env.wait_for("tts_audio_start")
        tasks = [asyncio.create_task(tts.flush())]
        await until(lambda: tts.extension.request.ending is not None)
        # The rest of A is dropped, the beginning of B is not.
        tasks.append(asyncio.create_task(tts.say("late", "A", end=False)))
        tasks.append(asyncio.create_task(tts.say("new", "B", end=False)))
        await asyncio.sleep(0.01)
        tts.env.audio_gate.set()
        await asyncio.wait_for(asyncio.gather(*tasks), 2)
        await tts.say("tail", "A")
        await tts.say("er", "B")
        await tts.ended(2)
        sent = [c.texts for c in server.connections if c.texts]
        assert sent == [["old"], ["new", "er"]]


async def test_invalid_input_neither_interrupts_nor_releases():
    async with FakeAniwaffle() as server, Harness(server) as tts:
        await tts.say("One. ", "A", end=False)
        await tts._data("tts_flush", {})
        await tts.say("Two. ", "A", end=False)
        await tts.env.wait_for("pcm_frame", 2)
        await tts.flush()
        await tts._data(
            "tts_text_input", {"request_id": "A", "text_input_end": True}
        )
        await tts.say("late", "A")
        await tts.say("new", "B")
        await tts.ended(2)
        assert tts.pcm() == b"".join(map(pcm_for, ("One. ", "Two. ", "new")))


async def test_only_a_few_interrupted_requests_are_remembered():
    async with FakeAniwaffle() as server, Harness(server) as tts:
        for index in range(20):
            await tts.say("a", f"r{index}", end=False)
            await tts.env.wait_for("tts_audio_start", index + 1)
            await tts.flush()
        assert list(tts.extension._unfinished) == [
            f"r{index}" for index in range(4, 20)
        ]


@pytest.mark.parametrize("flushed", [False, True])
async def test_nothing_is_processed_or_ended_after_a_stop(flushed):
    async with FakeAniwaffle() as server:
        async with Harness(server) as tts:
            tts.env.audio_gate = asyncio.Event()
            await tts.say("first.", "A", end=False)
            await tts.env.wait_for("tts_audio_start")
            tasks = [asyncio.create_task(tts.flush())] if flushed else []
            await asyncio.sleep(0.01)
            tasks.append(asyncio.create_task(tts.extension.on_stop(tts.env)))
            await asyncio.sleep(0.01)
            tasks.append(asyncio.create_task(tts.say("tail.", "A")))
            tasks.append(asyncio.create_task(tts.say("new", "B")))
            await asyncio.sleep(0.01)
            tts.env.audio_gate.set()
            await asyncio.wait_for(asyncio.gather(*tasks), 2)
            assert tts.extension.request.player.done()
        await asyncio.sleep(0.05)
        order = [name for name in tts.order() if name != "tts_flush_end"]
        assert order == ["tts_audio_start:A", "pcm_frame"]
        sent = [c.texts for c in server.connections if c.texts]
        assert sent == [["first."]]
        # The flush had already opened the connection for the next request.
        assert server.handshakes == 1 + flushed


@pytest.mark.parametrize("dump", [False, True])
async def test_stop_closes_the_connection_without_an_audio_end(tmp_path, dump):
    async with FakeAniwaffle(hold) as server:
        async with Harness(server, dump=dump, dump_path=str(tmp_path)) as tts:
            await tts.say("Hello.")
            await tts.env.wait_for("pcm_frame")
        # Nobody asked for one, and TEN's guarder counts it as an error.
        assert not tts.env.named("tts_audio_end")
        await asyncio.wait_for(server.connections[0].closed.wait(), 2)
        count = len(tts.env.events)
        await asyncio.sleep(0.05)
        assert server.handshakes == 1 and len(tts.env.events) == count
        status = tts.env.named("connection_status_changed")[-1]
        assert status["current"] == "disconnected"
        assert len(os.listdir(tmp_path)) == dump


# --- errors -----------------------------------------------------------------


async def test_invalid_configuration_ends_every_request_with_one_error():
    async with FakeAniwaffle() as server:
        params = {"api_key": f"{API_KEY}\n"}
        async with Harness(server, params=params) as tts:
            (error,) = tts.env.named("error")
            assert error["code"] == FATAL
            await tts.say("One.", "r1")
            await tts.say("Two. ", "r2", end=False)
            await tts.env.wait_for("error", 3)
            await tts.say("Three.", "r2")
            ends = await tts.ended(2)
            for end in ends:
                assert end["reason"] == ERROR
                assert end["request_event_interval_ms"] == 0
                assert end["request_total_audio_duration_ms"] == 0
            assert [e["id"] for e in tts.env.named("error")] == ["", "r1", "r2"]
        assert server.handshakes == 0
        assert API_KEY not in tts.everything()


@pytest.mark.parametrize(
    "answer,code,message",
    [
        (
            refusal(401, "api_key_disabled"),
            "api_key_disabled",
            "HTTP 401: Refused *** because of api_key_disabled.",
        ),
        (refusal(402), "http_402", "HTTP 402: Aniwaffle error http_402."),
        (refusal(403, "forbidden"), "forbidden", None),
        (refusal(404), "http_404", None),
    ],
)
async def test_refused_connection_says_why_and_is_not_repeated(
    answer, code, message
):
    async with FakeAniwaffle(refusals=[answer] * 9) as server:
        async with Harness(server) as tts:
            await tts.env.wait_for("error")
            await tts.say("One.", "r1")
            await tts.say("Two.", "r2")
            ends = await tts.ended(2)
            assert [e["reason"] for e in ends] == [ERROR, ERROR]
            errors = tts.env.named("error")
            assert [e["id"] for e in errors] == ["", "r1", "r2"]
            for error in errors:
                assert error["code"] == FATAL
                assert error["vendor_info"]["code"] == code
                assert message in (None, error["message"])
            status = tts.env.named("connection_status_changed")[-1]
            assert (status["current"], status["code"]) == (
                "disconnected",
                FATAL,
            )
            assert server.handshakes == 1
        assert API_KEY not in tts.everything()
        assert "secret page" not in tts.everything()


@pytest.mark.parametrize(
    "code,severity,reasons",
    [
        ("insufficient_credit", FATAL, [ERROR, ERROR]),
        ("invalid_voice", FATAL, [ERROR, ERROR]),
        ("a_new_code", NON_FATAL, [ERROR, REQUEST_END]),
    ],
)
async def test_vendor_errors_keep_their_code_and_release_the_request(
    code, severity, reasons
):
    script = failing(code, detail="What went wrong.")
    async with FakeAniwaffle(script) as server, Harness(server) as tts:
        await tts.say("One.", "r1")
        await tts.say("Two.", "r2")
        ends = await tts.ended(2)
        assert [e["reason"] for e in ends] == reasons
        error = tts.env.named("error")[0]
        assert error["code"] == severity
        assert error["vendor_info"] == {
            "vendor": "aniwaffle",
            "code": code,
            "message": "What went wrong.",
        }
        assert error["metadata"]["vendor_request_id"] == "rq_1"
        status = tts.env.named("connection_status_changed")[2]
        assert (status["current"], status["code"]) == ("disconnected", severity)


@pytest.mark.parametrize(
    "request_id,detail,severity,message",
    [
        (
            "",
            'Unknown tag in "private words".',
            NON_FATAL,
            "Aniwaffle refused the text (invalid_request).",
        ),
        (
            "rq_1",
            'Unknown tag in "private words".',
            NON_FATAL,
            "Aniwaffle refused the text (invalid_request, rq_1).",
        ),
        (
            "rq_1",
            "Use a model id from GET /v1/models, not private words.",
            FATAL,
            "Use a model id from GET /v1/models",
        ),
    ],
)
async def test_a_refused_text_is_not_quoted(
    request_id, detail, severity, message
):
    script = failing("invalid_request", detail=detail, request_id=request_id)
    async with FakeAniwaffle(script) as server, Harness(server) as tts:
        await tts.say("These are private words.")
        (error,) = await tts.env.wait_for("error")
        await tts.ended()
        assert (error["code"], error["message"]) == (severity, message)
        assert error["vendor_info"]["code"] == "invalid_request"
        assert "private words" not in str(tts.env.events)


@pytest.mark.parametrize("length", [2, 150])
async def test_fatal_error_ends_a_final_request_once(length):
    # Over the limit, the first part fails while the rest still waits.
    script = failing("invalid_voice")
    async with FakeAniwaffle(script) as server:
        async with Harness(server, params={"max_request_chars": 100}) as tts:
            await tts.say("a" * length, "r1")
            await tts.say("b", "r2")
            ends = await tts.ended(2)
            assert tts.order() == [
                "error",
                "tts_audio_end:r1",
                "error",
                "tts_audio_end:r2",
            ]
            for end in ends:
                assert end["reason"] == ERROR
                assert end["request_event_interval_ms"] == 0
                assert end["request_total_audio_duration_ms"] == 0


async def test_fatal_error_before_the_text_ends_releases_the_next_request():
    refusals = [refusal(503)] * 8
    async with FakeAniwaffle(refusals=refusals) as server:
        tts = Harness(server)
        await tts.__aenter__()
        await tts.env.wait_for("error")  # nobody has asked for speech yet
        await tts.say("One. ", "r1", end=False)
        await tts.say("Two.", "r2")
        await tts.ended(2)
        await tts.__aexit__()
        assert tts.order() == [
            "error",
            "error",
            "tts_audio_end:r1",
            "tts_audio_start:r2",
            "pcm_frame",
            "tts_audio_end:r2",
        ]
        assert tts.env.named("error")[1]["code"] == FATAL


async def test_failed_text_does_not_stop_the_rest_of_the_request():
    script = failing("invalid_request", detail="Bad tag.")
    async with FakeAniwaffle(script) as server, Harness(server) as tts:
        await tts.say("Bad text. ", end=False)
        await tts.env.wait_for("error")
        await tts.say("Good text.")
        (end,) = await tts.ended()
        # Part of the text is missing, so the request ends as an error.
        assert end["reason"] == ERROR
        assert tts.pcm() == pcm_for("Good text.")
        assert len(tts.env.named("error")) == 1


async def test_error_after_audio_is_not_retried():
    script = failing("provider_error", after=pcm_for("part"), retryable=True)
    async with FakeAniwaffle(script) as server, Harness(server) as tts:
        await tts.say("Hello.")
        (end,) = await tts.ended()
        assert end["reason"] == ERROR
        assert end["request_total_audio_duration_ms"] == 40
        assert tts.order() == [
            "tts_audio_start:r1",
            "pcm_frame",
            "error",
            "tts_audio_end:r1",
        ]


async def test_no_field_of_an_error_exposes_the_key():
    split_key = f"{API_KEY[:9]}\0{API_KEY[9:]}"
    script = failing(
        f"bad\n{API_KEY}",
        detail=f"\x1b[31m{split_key}\u202e " + "x" * 5000,
        request_id=f"rq {API_KEY}",
    )
    async with FakeAniwaffle(script) as server, Harness(server) as tts:
        await tts.say("Hello.")
        (error,) = await tts.env.wait_for("error")
        await tts.ended()
        assert error["vendor_info"]["code"] == "bad***"
        assert error["message"].startswith("[31m*** xxx")
        assert len(error["message"]) == 300
        assert error["metadata"]["vendor_request_id"] == "rq ***"
        config = tts.extension.config
        text = tts.everything() + repr(config) + config.model_dump_json()
        for part in (API_KEY, API_KEY[:8], API_KEY[-5:]):
            assert part not in text
        (log,) = [entry for entry in tts.env.logs if "config:" in entry]
        assert json.loads(log.removeprefix("config: "))["dump"] is False


async def test_status_events_name_the_voice_but_not_the_key():
    async with FakeAniwaffle() as server, Harness(server) as tts:
        (status, *_) = await tts.env.wait_for("connection_status_changed")
        assert status["metadata"]["vendor_metadata"] == {
            "url": server.url,
            "model": "waffle:0.1-flash-preview",
            "voice_id": "builtin_voice_068",
        }


async def test_no_network_is_fatal_for_the_request_but_not_for_the_next():
    async with FakeAniwaffle() as server, Harness(server) as tts:
        await tts.env.wait_for("connection_status_changed", 2)
        # Nothing listens on port 1.
        client = tts.extension.client
        address, client._url = client._url, "ws://127.0.0.1:1/ws"
        await tts.say("One.", "r1")
        await tts.ended()
        await tts.say("Two.", "r2")
        await tts.ended(2)
        error = tts.env.named("error")[-1]
        assert error["code"] == FATAL
        assert error["vendor_info"]["code"] == "connection_failed"
        client._url = address
        await tts.say("Three.", "r3")
        ends = await tts.ended(3)
        assert [e["reason"] for e in ends] == [REQUEST_END, ERROR, REQUEST_END]
