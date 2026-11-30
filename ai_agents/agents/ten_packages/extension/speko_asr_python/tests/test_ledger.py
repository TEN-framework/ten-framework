"""The stream ledger: what counts as sent, finalized and lost, and which
finalize a final answers. Each case is a race a review found in the earlier
design, now decided in one place."""

import asyncio

import pytest

from speko_asr_python.stream import ContinuingStream, StreamLedger

MS = 32  # bytes per ms of 16 kHz mono PCM


def ledger() -> StreamLedger:
    return StreamLedger(16_000 * 2, 2)


def test_a_segment_end_alone_never_counts_audio_as_sent():
    book = ledger()
    book.observe(accepted=200 * MS, delivered=100 * MS)
    book.final(
        {"text": "w", "segments": [{"text": "w", "start_ms": 0, "end_ms": 120}]}
    )
    assert book.sent == 100 * MS
    assert book.finalized_ms == 120


def test_covered_ms_acknowledges_audio_whose_write_failed():
    book = ledger()
    # The second 100 ms went out, its write failed, yet a final covered it.
    book.observe(accepted=200 * MS, delivered=100 * MS)
    book.final({"text": "w", "covered_ms": 200})
    assert book.sent == 200 * MS
    # And never past what the stream took.
    book.final({"text": "", "covered_ms": 900})
    assert book.sent == 200 * MS


def test_sent_never_goes_back_across_a_replay():
    book = ledger()
    book.observe(accepted=300 * MS, delivered=300 * MS)
    assert book.take_sent() == 300 * MS
    # A new socket's replay starts behind what an old one got.
    book.observe(accepted=300 * MS, delivered=100 * MS)
    assert book.sent == 300 * MS and book.take_sent() == 0


def test_the_first_covered_ms_decides_the_lost_span():
    book = ledger()
    book.observe(accepted=200 * MS, delivered=200 * MS)
    book.final(
        {"text": "w", "segments": [{"text": "w", "start_ms": 0, "end_ms": 180}]}
    )
    book.final({"text": "", "covered_ms": 100})
    # Once covered_ms comes, segments prove nothing past it.
    book.final(
        {
            "text": "x",
            "segments": [{"text": "x", "start_ms": 100, "end_ms": 190}],
        }
    )
    assert book.lost_ms() == (100, 200)


def test_a_new_session_is_final_only_up_to_its_replay_point():
    book = ledger()
    book.observe(accepted=500 * MS, delivered=500 * MS)
    book.final({"text": "w", "covered_ms": 400})
    book.resumed(300)
    assert book.lost_ms() == (300, 500)
    book.final({"text": "", "covered_ms": 450})
    assert book.lost_ms() == (450, 500)


def test_a_clean_close_loses_nothing():
    book = ledger()
    book.observe(accepted=500 * MS, delivered=500 * MS)
    book.closed_cleanly = True
    assert book.lost_ms() is None
    assert book.unsent() == 0


@pytest.mark.asyncio
async def test_an_answer_that_comes_while_its_commit_is_written_is_kept():
    book = ledger()
    book.committing()
    # The reader handles the answer before commit_audio returns its id.
    book.answer({"text": "hi", "commit_id": "speko-c1"})
    answered = book.committed("speko-c1")
    assert answered.done() and answered.result() is True


@pytest.mark.asyncio
async def test_a_commit_failed_while_written_is_no_acknowledgement():
    book = ledger()
    book.committing()
    book.answer(
        {"text": "", "commit_id": "speko-c1", "commit_failed": "session_closed"}
    )
    assert book.committed("speko-c1").result() is False


@pytest.mark.asyncio
async def test_a_late_answer_answers_nothing_once_forgotten():
    book = ledger()
    book.committing()
    answered = book.committed("speko-c1")
    book.forget("speko-c1")
    book.committing()
    book.answer({"text": "late", "commit_id": "speko-c1"})
    second = book.committed("speko-c2")
    assert not answered.done() and not second.done()


@pytest.mark.asyncio
async def test_a_stream_that_ends_fails_its_waiting_commits():
    book = ledger()
    book.committing()
    answered = book.committed("speko-c1")
    book.end_commits()
    assert answered.result() is False


class _Session:
    """What ContinuingStream reads of a session, and a commit whose answer
    the reader handles while the commit is still being written."""

    _appended = _delivered = 0
    _drainer = None
    recovering = False
    commit_ids = True

    def __init__(self) -> None:
        self.stream: ContinuingStream | None = None

    def _on_final(self, data):
        return []

    async def commit_audio(self) -> str:
        assert self.stream is not None
        await self.stream._handle(
            "transcript.final", {"text": "hi", "commit_id": "speko-c1"}
        )
        return "speko-c1"


@pytest.mark.asyncio
async def test_a_commit_completes_only_after_its_final_is_handled():
    order = []
    release = asyncio.Event()

    async def on_event(event):
        if event["type"] == "transcript.final":
            await release.wait()
            order.append("final handled")

    async def on_end(_error):
        return None

    session = _Session()
    stream = ContinuingStream(
        session,  # type: ignore[arg-type]
        sample_rate=16_000,
        channels=1,
        on_event=on_event,
        on_end=on_end,
    )
    session.stream = stream

    async def commit():
        _, answered = await stream.commit()
        await answered
        order.append("commit done")

    task = asyncio.create_task(commit())
    for _ in range(10):
        await asyncio.sleep(0)
    assert not task.done()
    release.set()
    await asyncio.wait_for(task, 1)
    assert order == ["final handled", "commit done"]


@pytest.mark.asyncio
async def test_a_final_answering_a_failed_commit_still_reports_its_words():
    from test_continuation import block, ms, resume, stub_session, StubSocket
    from speko_asr_python.continuation import _Audio

    # The first 2 s fell out of the log during an outage; the commit after
    # the replay lost the start of its audio, so it fails. Its final's words
    # are past the lost span: they are still the transcript.
    session = stub_session(StubSocket())
    stream = ContinuingStream(
        session, sample_rate=16_000, channels=1, on_event=None, on_end=None
    )
    session._log = [_Audio(ms(2_000), block(1) * 20)]
    session._appended = ms(4_000)
    await resume(session, 2_000)
    await session.send_audio(block(3) * 10)
    commit_id = await session.commit_audio()
    await asyncio.sleep(0.3)
    answered = session._on_final(
        {
            "text": "the rest",
            "commit_id": commit_id,
            "covered_ms": 4_900,
            "segments": [
                {"text": "the rest", "start_ms": 4_100, "end_ms": 4_900}
            ],
        }
    )
    assert [event.data.get("commit_failed") for event in answered] == [
        "audio_fell_out_of_log",
        None,
    ]
    assert answered[1].data["text"] == "the rest"
    assert "commit_id" not in answered[1].data
    assert stream.ledger is not None
    await session.aclose()


@pytest.mark.asyncio
async def test_covered_ms_over_a_write_in_flight_moves_the_replay_point():
    from test_continuation import block, ms, stub_session, StubSocket

    session = stub_session(StubSocket())
    ContinuingStream(
        session, sample_rate=16_000, channels=1, on_event=None, on_end=None
    )
    session._confirmed = True
    session._delivered = ms(100)
    session._appended = ms(200)
    # The second 100 ms is on the wire when its final arrives.
    session._ws.writing = ms(100)
    session._on_final({"text": "w2", "covered_ms": 200})
    assert session._trim == ms(200)
    await session.aclose()
