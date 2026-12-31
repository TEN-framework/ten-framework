"""The connection loop alone, for orderings that TEN's base class hides."""

import asyncio
import json
import logging
import os

import pytest

from aniwaffle_tts_python import aniwaffle_tts
from aniwaffle_tts_python.aniwaffle_tts import AniwaffleTTSClient, Utterance
from harness import (
    API_KEY,
    FakeAniwaffle,
    audio_event,
    failing,
    pcm_for,
    refusal,
    speak,
    until,
)

pytestmark = pytest.mark.asyncio


class Client(AniwaffleTTSClient):
    """Records the status reports; `hold` names one to stop at."""

    def __init__(self, server, hold=""):
        self.reports = []
        self.held = asyncio.Event()
        self.resume = asyncio.Event()

        async def on_status(status, error=None, seconds=0.0):
            self.reports.append((status, error.code if error else None))
            if status == hold and not self.held.is_set():
                self.held.set()
                await self.resume.wait()

        super().__init__(
            url=server.url,
            headers={"Authorization": f"Bearer {API_KEY}"},
            request={"output_format": "pcm_24000"},
            on_status=on_status,
        )

    async def __aenter__(self):
        self.start()
        return self

    async def __aexit__(self, *_):
        await self.close()
        assert self._task.done() and self._utterance is None

    def say(self, *texts, finish=True):
        utterance = Utterance()
        for text in texts:
            utterance.add_text(text)
        if finish:
            utterance.finish()
        self.submit(utterance)
        return utterance


async def read(utterance):
    """All audio, and the error code."""

    async def collect():
        return b"".join([chunk.pcm async for chunk in utterance])

    pcm = await asyncio.wait_for(collect(), 5)
    return pcm, utterance.error.code if utterance.error else None


async def within(awaitable):
    return await asyncio.wait_for(awaitable, 5)


@pytest.fixture(autouse=True)
def fast(monkeypatch):
    monkeypatch.setattr(aniwaffle_tts, "backoff_delay", lambda *_: 0.01)


@pytest.mark.parametrize("hold", ["disconnected", "failed"])
async def test_request_during_a_failure_report_is_not_lost(hold):
    # The connection fails for good while idle. The report is still being
    # sent when a request starts to wait.
    refusals = [refusal(503)] * 4
    async with FakeAniwaffle(refusals=refusals) as server:
        async with Client(server, hold=hold) as client:
            await within(client.held.wait())
            utterance = client.say("Hi.")
            await asyncio.sleep(0)
            client.resume.set()
            assert await read(utterance) == (pcm_for("Hi."), None)


async def test_a_crash_of_the_loop_reaches_the_request_and_is_not_final():
    async with FakeAniwaffle() as server, Client(server) as client:
        report, calls = client._on_status, []

        async def broken(status, **kwargs):
            calls.append(status)
            if len(calls) == 1:
                raise RuntimeError("TEN is gone")
            await report(status, **kwargs)

        client._on_status = broken
        assert await read(client.say("Hi.")) == (b"", "connection_failed")
        assert await read(client.say("Hi.")) == (pcm_for("Hi."), None)


@pytest.mark.parametrize("problem", ["raises", "blocks"])
@pytest.mark.parametrize("event", ["start", "text", "stop"])
async def test_failed_or_blocked_send_ends_the_wait_and_repeats_no_text(
    monkeypatch, problem, event
):
    # The connection stays open and silent, so only the sender can tell.
    monkeypatch.setattr(aniwaffle_tts, "SEND_TIMEOUT_SEC", 0.05)
    monkeypatch.setattr(aniwaffle_tts, "MAX_ATTEMPTS", 2)
    real_connect = AniwaffleTTSClient._connect

    async def connect(self):
        websocket = await real_connect(self)
        real_send = websocket.send

        async def send(message):
            attempts.append(json.loads(message)["event"])
            if attempts[-1] in broken:
                if problem == "raises":
                    raise OSError("broken")
                await asyncio.Event().wait()
            await real_send(message)

        websocket.send = send
        return websocket

    async def silent(connection):
        await connection.socket.wait_closed()

    attempts, broken = [], [event]
    monkeypatch.setattr(AniwaffleTTSClient, "_connect", connect)
    scripts = [silent] * (2 if event == "start" else 1)
    async with FakeAniwaffle(*scripts) as server:
        async with Client(server) as client:
            utterance = client.say("Hi.")
            _, error = await read(utterance)
            broken.clear()
            assert error == (
                "timeout" if problem == "blocks" else "connection_failed"
            )
            # Only a request without any text is tried again.
            unsent = event == "start"
            assert attempts.count("start") == (2 if unsent else 1)
            assert utterance.error.fatal == unsent
            charge = "may be charged" in utterance.error.message
            assert charge == (not unsent)
            assert await read(client.say("Next.")) == (pcm_for("Next."), None)


async def cut(connection):
    """Take everything, then lose the connection without an answer."""
    await connection.receive_until("stop")
    connection.socket.transport.abort()


@pytest.mark.parametrize(
    "script,code",
    [
        (cut, "connection_closed"),
        (
            failing("provider_unavailable", retryable=True),
            "provider_unavailable",
        ),
        (
            failing("rate_limited", retryable=True, after=pcm_for("part")),
            "rate_limited",
        ),
    ],
    ids=["lost", "outage", "limit after audio"],
)
async def test_text_that_may_have_arrived_is_sent_once(script, code):
    async with FakeAniwaffle(script) as server, Client(server) as client:
        utterance = client.say("Pay once.")
        assert (await read(utterance))[1] == code
        assert utterance.error.message.endswith("may be charged.")
        assert not utterance.error.fatal
        assert await read(client.say("Next.")) == (pcm_for("Next."), None)
        assert [c.texts for c in server.connections if c.texts] == [
            ["Pay once."],
            ["Next."],
        ]


@pytest.mark.parametrize(
    "events",
    [[], [{"event": "usage"}], [audio_event(b"")], [audio_event(b"\1")]],
    ids=["silence", "control", "empty", "half a sample"],
)
async def test_only_audio_counts_as_progress(monkeypatch, events):
    monkeypatch.setattr(aniwaffle_tts, "PROGRESS_TIMEOUT_SEC", 0.2)

    async def endless(connection):
        await connection.receive_until("stop")
        for event in events:
            await connection.send(event)
        while events and events[0] != audio_event(b"\1"):
            await connection.send(*events)
            await asyncio.sleep(0.01)
        await connection.socket.wait_closed()

    async with FakeAniwaffle(endless) as server, Client(server) as client:
        assert await read(client.say("Hi.")) == (b"", "timeout")
        assert [c.texts for c in server.connections if c.texts] == [["Hi."]]


async def test_unread_audio_is_bounded_and_dropped_by_a_cancel():
    sent = 0
    event = audio_event(os.urandom(200_000))  # silence would be compressed

    async def flood(connection):
        nonlocal sent
        await connection.receive_until("flush")
        while True:
            await connection.send(event)
            sent += 1

    async with FakeAniwaffle(flood) as server, Client(server) as client:
        utterance = client.say("Hi.", finish=False)
        for _ in range(20):
            await asyncio.sleep(0.02)
            assert utterance.chunks.qsize() <= aniwaffle_tts.MAX_CHUNKS
        before = sent
        await asyncio.sleep(0.1)
        assert sent == before  # the vendor is held back
        client.cancel(utterance)
        assert await read(utterance) == (b"", None)
        await within(server.connections[0].closed.wait())
        assert await read(client.say("Next.")) == (pcm_for("Next."), None)


@pytest.mark.parametrize("moment", ["connecting", "retrying"])
@pytest.mark.parametrize("action", ["cancel", "close"])
async def test_cancel_and_close_while_not_connected(
    monkeypatch, moment, action
):
    if moment == "retrying":
        monkeypatch.setattr(aniwaffle_tts, "backoff_delay", lambda *_: 0.3)
    refusals = [refusal(503)] if moment == "retrying" else []
    async with FakeAniwaffle(refusals=refusals) as server:
        async with Client(server, hold="connecting") as client:
            await within(client.held.wait())
            utterance = client.say("Hi.")
            if moment == "retrying":
                client.resume.set()
                report = ("disconnected", "http_503")
                await until(lambda: report in client.reports)
            if action == "close":
                await within(client.close())
                assert await read(utterance) == (b"", None)
                assert await read(client.say("No.")) == (b"", "closed")
                return
            client.cancel(utterance)
            client.resume.set()
            assert await read(utterance) == (b"", None)
            assert await read(client.say("Next.")) == (pcm_for("Next."), None)
            assert [c.texts for c in server.connections if c.texts] == [
                ["Next."]
            ]


@pytest.mark.parametrize(
    "script,code,handshakes",
    [
        (failing("insufficient_credit"), "insufficient_credit", 1),
        (failing("invalid_voice"), "invalid_voice", 1),
        (
            failing(
                "invalid_request",
                detail="Use a model id from GET /v1/models, or omit model.",
            ),
            "invalid_request",
            1,
        ),
        # A bad line says nothing about the next one.
        (failing("invalid_request", detail="Unbalanced tag."), None, 3),
    ],
)
async def test_permanent_errors_stop_the_connections(script, code, handshakes):
    async with FakeAniwaffle(script) as server, Client(server) as client:
        await read(client.say("One."))
        assert (await read(client.say("Two.")))[1] == code
        await asyncio.sleep(0.05)
        assert server.handshakes == handshakes


async def test_only_the_configured_address_gets_the_key(caplog):
    async with FakeAniwaffle() as other:
        redirect = refusal(302, Location=other.url)
        async with FakeAniwaffle(refusals=[redirect]) as server:
            async with Client(server) as client:
                with caplog.at_level(logging.DEBUG):
                    assert await read(client.say("Hi.")) == (b"", "http_302")
                assert server.handshakes == 1
        assert other.handshakes == 0
    ours = [r for r in caplog.records if r.name != "websockets.server"]
    assert API_KEY not in str([record.getMessage() for record in ours])


@pytest.mark.parametrize("code", [1011, None])
async def test_a_used_connection_that_drops_is_reported(code):
    async def drop(connection):
        await connection.receive_until("flush")
        await connection.send(audio_event(pcm_for("part")))
        if code:
            await connection.socket.close(code)
        else:
            await asyncio.sleep(0.05)
            connection.socket.transport.abort()

    async with FakeAniwaffle(drop) as server, Client(server) as client:
        utterance = client.say("Hello.")
        lost = "connection_closed"
        assert await read(utterance) == (pcm_for("part"), lost)
        assert str(code or "none") in utterance.error.message
        assert not utterance.error.fatal
        assert ("disconnected", lost) in client.reports
        assert await read(client.say("Next.")) == (pcm_for("Next."), None)
        assert [c.texts for c in server.connections if c.texts] == [
            ["Hello."],
            ["Next."],
        ]


async def test_unused_connection_is_replaced_and_attempts_are_bounded():
    async def drop(connection):
        await connection.socket.close(1011)

    async with FakeAniwaffle(*[drop] * 4) as server, Client(server) as client:
        report = ("failed", "connection_closed")
        await until(lambda: report in client.reports)
        await asyncio.sleep(0.05)
        assert server.handshakes == 4
        assert await read(client.say("Hi.")) == (pcm_for("Hi."), None)


async def test_only_a_refusal_is_retried_and_only_after_a_short_wait():
    busy = failing("rate_limited", retryable=True)  # does not say how long
    long = failing("rate_limited", retryable=True, retry_after_s=60)
    async with FakeAniwaffle(busy, speak, long) as server:
        async with Client(server) as client:
            pcm = pcm_for("One. ") + pcm_for("Two.")
            assert await read(client.say("One. ", "Two.")) == (pcm, None)
            utterance = client.say("Three.")
            assert await read(utterance) == (b"", "rate_limited")
            assert not utterance.error.fatal
            server.refusals = [refusal(503)] * 4
            utterance = client.say("Four.")
            assert await read(utterance) == (b"", "http_503")
            assert utterance.error.fatal and utterance.error.retryable
            assert await read(client.say("Five.")) == (pcm_for("Five."), None)


@pytest.mark.parametrize(
    "event,status,retryable,shortest,longest",
    [
        ({"code": "rate_limited", "retryable": True}, 0, True, 5, 6),
        ({"code": "rate_limited", "retry_after_s": 2}, 429, True, 2, 2),
        ({"code": "rate_limited", "retryable": False}, 429, False, 5, 6),
        ({"code": "rate_limited", "retryable": False}, 0, False, 5, 6),
        ({}, 429, True, 5, 6),
        ({}, 503, True, 0, 0),
        ({"retryable": False}, 503, False, 0, 0),
        ({"retry_after_s": -1}, 503, True, 0, 0),
    ],
)
async def test_the_api_decides_about_a_retry(
    event, status, retryable, shortest, longest
):
    async with FakeAniwaffle() as server:
        client = Client(server)
        waits = set()
        for _ in range(20):
            error = client._reported_error(event, status)
            assert error.retryable is retryable
            waits.add(error.retry_after_sec)
        assert shortest <= min(waits) and max(waits) <= longest
        assert len(waits) == (20 if shortest == 5 else 1)


async def test_no_task_is_left_after_close():
    before = asyncio.all_tasks()
    async with FakeAniwaffle() as server:
        async with Client(server) as client:
            for index in range(20):
                await read(client.say(f"word {index}"))
        ours = [
            task
            for task in asyncio.all_tasks() - before
            if "aniwaffle_tts.py" in repr(task)
        ]
        assert not ours


def _delay(*args):
    return [aniwaffle_tts.backoff_delay(*args) for _ in range(50)]


async def test_backoff_grows_to_a_limit(monkeypatch):
    monkeypatch.undo()
    assert all(0.375 <= delay <= 0.5 for delay in _delay(1, 0))
    assert all(1.5 <= delay <= 2 for delay in _delay(3, 0))
    assert all(4.5 <= delay <= 6 for delay in _delay(9, 0))
    assert set(_delay(1, 5.5)) == {5.5}
