"""One continuing Router stream: the vendored session and its ledger.

``continuation.py`` (vendored unchanged from the Speko gateway) keeps a dropped
stream going across new Router sessions. This module is the thin layer the
extension needs around it, and the only place that keeps account of a stream:

- ``StreamLedger`` holds what was accepted, sent (delivered or acknowledged),
  finalized and lost, and the commits waiting for their answers. It is fed
  from the session itself and from the events the session yields, nowhere
  else, so the extension only maps it onto TEN's timeline and turns.
- ``ContinuingStream`` owns one ``ContinuingSpeechSession`` and its reader,
  feeds the ledger, and hands the events on as plain dicts.

Positions are bytes of the stream's audio, each counted once however often it
is replayed; times are ms on the stream's one timeline (the session puts every
new session's times on it).
"""

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any

from .continuation import ContinuingSpeechSession
from .continuation_compat import GatewayError

EventHandler = Callable[[dict[str, Any]], Awaitable[None]]
EndHandler = Callable[[BaseException | None], Awaitable[None]]


class StreamLedger:
    """The one account of a continuing stream.

    - accepted: audio the stream took (the end of its replay log).
    - sent: audio a provider got: the furthest write any socket completed,
      or the furthest audio a final's covered_ms acknowledged, which can be
      finalized before its write returns or even when the write then fails.
      It never goes back and never passes accepted.
    - finalized_ms: how far the transcript is final. On a session that sends
      covered_ms, its latest covered_ms (that alone counts once sent);
      otherwise the end of the latest emitted timed segment. A new session
      starts again at its replay point.
    - lost: when the stream ends without the Router's session.closed, the
      audio from finalized_ms to accepted.
    - commits: commit id to the finalize waiting for its answer.
    """

    def __init__(self, bytes_per_second: int, frame: int) -> None:
        self._bytes_per_second = bytes_per_second
        self._frame = frame
        self.accepted = 0
        self.sent = 0
        self._taken = 0
        self.finalized_ms = 0
        self._covered = False
        self.closed_cleanly = False
        self._commits: dict[str, asyncio.Future[bool]] = {}
        # The answer that came while its commit was being written, before
        # commit() learned the id: (commit id, answered with a transcript).
        self._early: tuple[str, bool] | None = None
        self._committing = False

    def ms(self, position: int) -> int:
        return position * 1000 // self._bytes_per_second

    def position(self, ms: int) -> int:
        position = ms * self._bytes_per_second // 1000
        return position - position % self._frame

    # Audio -----------------------------------------------------------------

    def observe(self, accepted: int, delivered: int) -> None:
        """The session's log end and its current socket's completed writes."""
        self.accepted = max(self.accepted, accepted)
        self._send_to(delivered)

    def _send_to(self, position: int) -> None:
        self.sent = max(self.sent, min(position, self.accepted))

    def take_sent(self) -> int:
        """Bytes newly sent since the last call (or since counted())."""
        new = max(0, self.sent - self._taken)
        self._taken = max(self._taken, self.sent)
        return new

    def counted(self) -> None:
        """The owner counted all accepted audio as sent itself (a stream run
        as a plain session): take_sent() never reports it again."""
        self._taken = max(self._taken, self.accepted)

    def unsent(self) -> int:
        """Bytes accepted that no provider got (final once the stream ends)."""
        return self.accepted - self.sent

    # Transcript ------------------------------------------------------------

    def final(self, data: dict[str, Any]) -> None:
        """A final as the session emitted it (repeats already dropped)."""
        covered = data.get("covered_ms")
        if type(covered) is int and covered >= 0:
            self.finalized_ms = (
                max(self.finalized_ms, covered) if self._covered else covered
            )
            self._covered = True
            self._send_to(self.position(covered))
            return
        if self._covered:
            return
        for segment in data.get("segments") or ():
            end = segment.get("end_ms") if isinstance(segment, dict) else None
            if type(end) is int:
                self.finalized_ms = max(self.finalized_ms, end)

    def resumed(self, start_ms: int) -> None:
        """A new session replays from start_ms: nothing after it is final."""
        self.finalized_ms = start_ms
        self._covered = False

    def lost_ms(self) -> tuple[int, int] | None:
        """Once ended: the span no final closed, unless closed cleanly."""
        end = self.ms(self.accepted)
        if self.closed_cleanly or end <= self.finalized_ms:
            return None
        return self.finalized_ms, end

    # Commits ---------------------------------------------------------------

    def committing(self) -> None:
        self._committing, self._early = True, None

    def committed(self, commit_id: str | None) -> asyncio.Future[bool]:
        """The answer to a commit just written: True with a transcript (an
        empty one too), False when the stream could not answer it."""
        future: asyncio.Future[bool] = (
            asyncio.get_running_loop().create_future()
        )
        early, self._early, self._committing = self._early, None, False
        if commit_id is None:
            future.set_result(False)
        elif early is not None and early[0] == commit_id:
            future.set_result(early[1])
        else:
            self._commits[commit_id] = future
        return future

    def forget(self, commit_id: str | None) -> None:
        """Its finalize stopped waiting: a late answer is a plain final."""
        self._committing = False
        if commit_id is not None:
            self._commits.pop(commit_id, None)

    def answer(self, data: dict[str, Any]) -> asyncio.Future[bool] | None:
        """The finalize a final answers, and whether it was answered."""
        commit_id = data.get("commit_id")
        if not isinstance(commit_id, str):
            return None
        answered = not data.get("commit_failed")
        future = self._commits.pop(commit_id, None)
        if future is None:
            if self._committing:
                self._early = (commit_id, answered)
            return None
        if not future.done():
            future.set_result(answered)
        return None

    def end_commits(self) -> None:
        """The stream ended: no waiting commit will be answered."""
        self._committing = False
        for future in self._commits.values():
            if not future.done():
                future.set_result(False)
        self._commits.clear()


class ContinuingStream:
    """A continuing session, its reader and its ledger.

    on_event gets every event as a dict, the ledger already updated for it;
    on_end gets why the stream ended (None after session.closed).
    """

    def __init__(
        self,
        session: ContinuingSpeechSession,
        *,
        sample_rate: int,
        channels: int,
        on_event: EventHandler,
        on_end: EndHandler,
    ) -> None:
        self.session = session
        self.ledger = StreamLedger(sample_rate * 2 * channels, 2 * channels)
        self.usage: dict[str, Any] = {}
        self._on_event = on_event
        self._on_end = on_end
        self._reader: asyncio.Task[None] | None = None
        self._wrap_finals()

    def start(self) -> None:
        self._reader = asyncio.create_task(self._read())

    @property
    def reader(self) -> asyncio.Task[None] | None:
        return self._reader

    @property
    def recovering(self) -> bool:
        return self.session.recovering

    @property
    def commit_ids(self) -> bool:
        return self.session.commit_ids

    @property
    def live(self) -> bool:
        """The current socket takes writes: no drop is pending."""
        # pylint: disable-next=protected-access
        return self.session._live and not self.session.recovering

    @property
    def socket_closed_cleanly(self) -> bool:
        """The current socket ended with a complete close handshake."""
        websocket = self.session._ws  # pylint: disable=protected-access
        return getattr(websocket, "clean_close", False) is True

    @property
    def ends_like_plain(self) -> bool:
        """A drop ends this stream as a plain session's: continuation only
        for exact streams ("auto"), and no session sent covered_ms yet."""
        # pylint: disable-next=protected-access
        return self.session._exact_only and not self.session._exact_seen

    def _wrap_finals(self) -> None:
        """The only change to the vendored session's behaviour: one step
        before it reads a final, on its own state.

        A final that answers a commit whose audio partly fell out of the log
        is held back whole by the session. Its words are past the lost span
        (reported as a session.gap) and are the transcript: the commit still
        fails, and the final goes on without its id.
        """
        session = self.session
        on_final = session._on_final  # pylint: disable=protected-access

        def wrapped(data: dict[str, Any]) -> list[Any]:
            return self._unfail(data) + on_final(data)

        session._on_final = wrapped  # pylint: disable=protected-access

    # pylint: disable=protected-access
    def _unfail(self, data: dict[str, Any]) -> list[Any]:
        session = self.session
        commit_id = data.get("commit_id")
        if not isinstance(commit_id, str) or commit_id not in session._failing:
            return []
        session._failing.discard(commit_id)
        commit = session._pending.get(commit_id)
        if commit is None:
            return []
        session._log = [entry for entry in session._log if entry is not commit]
        del data["commit_id"]
        return session._fail_commits([commit], "audio_fell_out_of_log")

    # pylint: enable=protected-access

    def _observe(self) -> None:
        session = self.session
        # pylint: disable-next=protected-access
        self.ledger.observe(session._appended, session._delivered)

    async def send_audio(self, audio: bytes) -> None:
        try:
            await self.session.send_audio(audio)
        finally:
            self._observe()

    async def commit(self) -> tuple[str | None, asyncio.Future[bool]]:
        """Write a commit: its id, and whether it was answered."""
        self.ledger.committing()
        try:
            commit_id = await self.session.commit_audio()
        except BaseException:
            self.ledger.forget(None)
            raise
        return commit_id, self.ledger.committed(commit_id)

    async def finish(self) -> None:
        await self.session.finish()

    async def aclose(self) -> None:
        """Close the session and wait for its reader and replay to stop."""
        session = self.session
        drainer = session._drainer  # pylint: disable=protected-access
        await session.aclose()
        reader = self._reader
        if reader is not None and reader is not asyncio.current_task():
            reader.cancel()
            await asyncio.gather(reader, return_exceptions=True)
        if drainer is not None:
            await asyncio.gather(drainer, return_exceptions=True)
        self._observe()
        self.ledger.end_commits()

    async def _read(self) -> None:
        error: BaseException | None = None
        try:
            async for item in self.session.events():
                if await self._handle(item.type, dict(item.data)):
                    break
        except GatewayError as caught:
            error = caught
        except Exception as caught:  # pragma: no cover - transport-specific
            error = caught
        finally:
            self._observe()
            self.ledger.end_commits()
        await self._on_end(error)

    async def _handle(self, kind: str, data: dict[str, Any]) -> bool:
        """Account for one event and hand it on; True once it is the last."""
        self._observe()
        ledger = self.ledger
        if kind == "usage.progress":
            self.usage = data
            await self._on_event({"type": "usage.updated", "usage": data})
            return False
        if kind == "usage.reported":
            self.usage = data
            return False
        if kind == "session.closed":
            ledger.closed_cleanly = True
            await self._on_event({"type": kind, "usage": self.usage})
            return True
        if kind == "session.reconnecting":
            # The dropped socket is still the session's own here.
            dropped = self.session._ws  # pylint: disable=protected-access
            data["clean"] = (
                data.get("cause") == "socket_closed"
                and getattr(dropped, "clean_close", False) is True
            )
        elif kind in {"session.continued", "session.restarted"}:
            # pylint: disable-next=protected-access
            ledger.resumed(self.session._session_start_ms)
        elif kind == "transcript.final":
            ledger.final(data)
        await self._on_event({"type": kind, **data})
        if kind == "transcript.final":
            # Answered only once the final is handled: the finalize must not
            # end ahead of the final that answers it.
            ledger.answer(data)
        return False
