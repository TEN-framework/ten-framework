import asyncio
import json
import re
import uuid
from collections.abc import Awaitable, Callable
from typing import Any
from urllib.parse import urlparse, urlunparse

import websockets
from websockets.asyncio.client import ClientConnection
from websockets.exceptions import InvalidStatus, WebSocketException

from .continuation import (
    ContinuingSpeechSession,
    DialCancelled,
    DialRefused,
    DialUnknown,
    Limits,
)
from .continuation_compat import ClientWebSocketResponse, GatewayError
from .stream import ContinuingStream

EventHandler = Callable[[dict[str, Any]], Awaitable[None]]
DisconnectHandler = Callable[["SpekoRouterError | None"], Awaitable[None]]


def _safe_code(code: Any) -> str:
    """A Router error code, when it looks like one."""
    text = code if isinstance(code, str) else ""
    return text if re.fullmatch(r"[A-Za-z0-9_.-]{1,128}", text) else ""


class SpekoRouterError(Exception):
    def __init__(
        self,
        code: str,
        message: str,
        *,
        retryable: bool = False,
        request_id: str = "",
        hint: str = "",
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.retryable = retryable
        self.request_id = request_id
        self.hint = hint

    @classmethod
    def from_event(cls, event: dict[str, Any]) -> "SpekoRouterError":
        """A Router error event, without the Router's own message: it is
        logged and reported, and it is not ours to repeat."""
        error = event.get("error", {})
        error = error if isinstance(error, dict) else {}
        code = _safe_code(error.get("code")) or "relay_error"
        request_id = error.get("request_id")
        return cls(
            code,
            f"Speko Router error ({code})",
            retryable=bool(error.get("retryable", False)),
            request_id=(
                request_id
                if isinstance(request_id, str)
                and re.fullmatch(r"[A-Za-z0-9._:-]{1,128}", request_id)
                else ""
            ),
            hint=str(error.get("hint", "")),
        )


class SpekoCommitTimeout(SpekoRouterError):
    """input.commit got no transcript.final; the session itself is intact."""


class SpekoContinuationError(SpekoRouterError):
    """A continuing stream could not be continued. Its cause, even a refused
    route, proves nothing about a fresh session, which classifies its own
    handshake."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        # The Router refused the continuation outright: an answer, not an
        # outage.
        self.refused = False

    def as_refusal(self) -> "SpekoContinuationError":
        self.refused = True
        return self


# Router errors a new session cannot fix.
NEVER_RETRY_CODES = frozenset(
    {
        "invalid_request",
        "authentication_failed",
        "insufficient_credit",
        "budget_exhausted",
    }
)

# Refusals of the account itself: a fresh session would be refused the same
# way, so they end the stream even when a continuation met them.
ACCOUNT_REFUSAL_CODES = frozenset(
    {"authentication_failed", "insufficient_credit"}
)

# Refusals the continuing session answers by dialing again, so they never end
# its recovery as a refusal.
_SESSION_RETRIES = frozenset(
    {"request_in_progress", "request_already_started", "concurrency_exhausted"}
)


def _gives_up(code: str, retryable: bool) -> bool:
    """The continuing session ends its recovery on this refusal."""
    return code not in _SESSION_RETRIES and (
        not retryable or code in NEVER_RETRY_CODES
    )


def _plain_end_error(
    error: BaseException, clean: bool
) -> SpekoRouterError | None:
    """A drop of a stream that was not continued, as the plain session reports
    it: a clean close is no error, the Router's error keeps its code and
    retry hint, and anything else is a retryable relay_error."""
    code = _safe_code(getattr(error, "code", ""))
    if isinstance(error, GatewayError) and code:
        request_id = getattr(error, "request_id", "")
        return SpekoRouterError(
            code,
            f"Speko Router error ({code})",
            retryable=getattr(error, "relay_retryable", False) is True,
            request_id=request_id if isinstance(request_id, str) else "",
        )
    if isinstance(error, GatewayError) and clean:
        return None
    return SpekoRouterError(
        "relay_error",
        "Speko ASR session closed before final transcript",
        retryable=True,
    )


def _stream_error(error: BaseException) -> SpekoRouterError:
    """Why a continuing stream ended, without the Router's own words."""
    if isinstance(error, SpekoRouterError):
        return error
    code = _safe_code(getattr(error, "code", "")) or "relay_error"
    if code == "retry_exhausted" or code in ACCOUNT_REFUSAL_CODES:
        # The owner's reconnect ceiling, or the account refused: no new
        # session can help.
        return SpekoRouterError(
            code,
            f"Speko ASR stream could not be continued ({code})",
            retryable=False,
        )
    request_id = getattr(error, "request_id", "")
    return SpekoContinuationError(
        code,
        f"Speko ASR stream could not be continued ({code})",
        retryable=code not in NEVER_RETRY_CODES,
        request_id=request_id if isinstance(request_id, str) else "",
    )


def _upgrade_error(error: InvalidStatus) -> SpekoRouterError:
    """A refused WebSocket upgrade as a SpekoRouterError."""
    try:
        event = json.loads(error.response.body)
    except (ValueError, TypeError):
        event = {}
    if isinstance(event, dict) and isinstance(event.get("error"), dict):
        return SpekoRouterError.from_event(event)
    status = error.response.status_code
    code = {
        400: "invalid_request",
        401: "authentication_failed",
        403: "authentication_failed",
        402: "insufficient_credit",
        404: "route_not_found",
        429: "rate_limited",
    }.get(status, "relay_error")
    return SpekoRouterError(
        code,
        f"Speko Router WebSocket upgrade failed ({status})",
        retryable=status >= 500 or status == 429,
    )


# Set on a transcript.final that answers a commit whose caller stopped waiting
# (timeout); holds the context that caller passed to commit().
LATE_COMMIT_CONTEXT = "speko_late_commit_context"

# Timed-out commits kept for a late answer. One more means the Router has
# stopped answering: that timeout resets the session instead.
MAX_ABANDONED_COMMITS = 3


class _PendingCommit:
    """An input.commit sent and not yet answered by a transcript.final."""

    def __init__(self, commit_id: str, context: Any) -> None:
        self.answered: asyncio.Future[None] = (
            asyncio.get_running_loop().create_future()
        )
        # An abandoned commit's failure has nobody awaiting it.
        self.answered.add_done_callback(
            lambda future: future.cancelled() or future.exception()
        )
        self.commit_id = commit_id
        self.context = context
        self.abandoned = False


def websocket_url(base_url: str, path: str) -> str:
    parsed = urlparse(base_url)
    scheme = {"https": "wss", "http": "ws"}.get(parsed.scheme, parsed.scheme)
    base_path = parsed.path.rstrip("/")
    return urlunparse((scheme, parsed.netloc, f"{base_path}{path}", "", "", ""))


class SpekoASRClient:
    def __init__(
        self,
        *,
        api_key: str,
        base_url: str,
        configure: dict[str, Any],
        ready_timeout_sec: float,
        finalize_timeout_sec: float,
        on_event: EventHandler,
        on_disconnect: DisconnectHandler,
        continuation: bool | str = False,
        before_redial: Callable[[], Awaitable[None]] | None = None,
        sample_rate: int = 16000,
        channels: int = 1,
    ) -> None:
        self.api_key = api_key
        self.url = websocket_url(base_url, "/v1/stt/stream")
        self.configure = configure
        self.ready_timeout_sec = ready_timeout_sec
        self.finalize_timeout_sec = finalize_timeout_sec
        self.on_event = on_event
        self.on_disconnect = on_disconnect
        # Ask the Router to continue a dropped stream in a new session; used
        # only when its session.ready confirms continuation and commit ids.
        self.continuation = continuation
        # Awaited before every redial of a continuing stream: the owner's
        # reconnect policy. Raising GatewayError(code="retry_exhausted") ends
        # the stream; DialCancelled drops the redial.
        self.before_redial = before_redial
        self.sample_rate = sample_rate
        self.channels = channels

        self.request_id = ""
        self.route: dict[str, Any] = {}
        self.usage: dict[str, Any] = {}
        self._ws: ClientConnection | None = None
        self._listener_task: asyncio.Task[None] | None = None
        # Sent commits by commit_id, oldest first. The Router answers each
        # input.commit with exactly one transcript.final.
        self._pending_commits: dict[str, _PendingCommit] = {}
        # Set from session.ready "commit_ids": the Router stamps each answer
        # with its commit's commit_id, so only that final answers it and a
        # final without one is the provider's own. Without it the Router
        # answers commits in order.
        self._correlated = False
        self._audio_since_commit = False
        self._ready = False
        self._closing = False
        # Set while a continuing stream carries the session.
        self.stream: ContinuingStream | None = None
        # Why the continuing stream ended, once it has.
        self._failure: SpekoRouterError | None = None
        # Set by the owner: where this client's stream starts on the provider
        # timeline, and the bytes of frames the stream refused.
        self.origin_ms = 0
        self.refused_bytes = 0
        # The latest continuation dial was refused outright (not an outage).
        self._refused = False

    @property
    def is_ready(self) -> bool:
        return self._ready and not self._closing and self._ws is not None

    @property
    def continuing(self) -> bool:
        """A continuing stream carries the session."""
        return self.stream is not None

    @property
    def plain_like(self) -> bool:
        """The stream ends as a plain session would ("auto" before
        covered_ms): sends, commits and answers follow the plain rules."""
        return self.stream is not None and self.stream.ends_like_plain

    @property
    def recovering(self) -> bool:
        """The continuing stream is between a drop and catching up."""
        return self.stream is not None and self.stream.recovering

    def stop_redials(self) -> None:
        """Called when the owner stops or replaces this client, before it
        waits for anything: from here no redial opens a socket."""
        self._closing = True
        if self.stream is not None:
            self.stream.session.client_closed()

    def _cancel_dial(self) -> DialCancelled:
        # The session then ends its stream instead of dialing again.
        if self.stream is not None:
            self.stream.session.client_closed()
        return DialCancelled()

    async def connect(self) -> None:
        if self.is_ready:
            return

        self._closing = False
        configure = dict(self.configure)
        if self.continuation:
            # An empty continuation asks the Router to confirm that it can
            # continue this stream later.
            configure["continuation"] = {}
        try:
            self._ws = await self._open_socket(uuid.uuid4().hex)
            if self._closing:
                # Stopped or replaced while the socket opened: no configure
                # goes out, so no session starts.
                raise SpekoRouterError(
                    "relay_error", "Speko ASR client closed", retryable=True
                )
            configure_frame = json.dumps(configure, separators=(",", ":"))
            await self._ws.send(configure_frame)
            raw = await asyncio.wait_for(
                self._ws.recv(), timeout=self.ready_timeout_sec
            )
            event = self._decode_text_event(raw)
            if event.get("type") == "error":
                raise SpekoRouterError.from_event(event)
            if event.get("type") != "session.ready":
                raise SpekoRouterError(
                    "relay_error",
                    "Expected session.ready from Speko Router",
                    retryable=True,
                )
            self.request_id = str(event.get("request_id", ""))
            self.route = dict(event.get("route", {}))
            self._pending_commits.clear()
            self._correlated = event.get("commit_ids") is True
            self._audio_since_commit = False
            self.stream = None
            if (
                self.continuation
                and event.get("continuation") is True
                # Without commit ids a replayed, already answered commit
                # could answer a later finalize: continue only with them.
                and event.get("commit_ids") is True
            ):
                self.stream = self._continuing_stream(event)
            self._ready = True
            await self.on_event(event)
            if self.stream is not None:
                self.stream.start()
            else:
                self._listener_task = asyncio.create_task(self._listen())
        except InvalidStatus as error:
            await self._close_socket()
            raise _upgrade_error(error) from error
        except (Exception, asyncio.CancelledError):
            await self._close_socket()
            raise

    async def _open_socket(self, idempotency_key: str) -> ClientConnection:
        return await websockets.connect(
            self.url,
            additional_headers={
                "Authorization": f"Bearer {self.api_key}",
                "Idempotency-Key": idempotency_key,
            },
            open_timeout=self.ready_timeout_sec,
            close_timeout=2.0,
        )

    def _continuing_stream(self, ready: dict[str, Any]) -> ContinuingStream:
        assert self._ws is not None
        route = ready.get("route")
        session = ContinuingSpeechSession(
            dial=self._dial,
            configure=dict(self.configure),
            websocket=ClientWebSocketResponse(self._ws),
            ready=ready,
            metadata={
                "request_id": str(ready.get("request_id", "")),
                "route": dict(route) if isinstance(route, dict) else {},
            },
            sample_rate=self.sample_rate,
            channels=self.channels,
            # "auto": continue only a stream that has had covered_ms (an
            # exact seam); before that a drop ends it as a plain session.
            exact_only=self.continuation == "auto",
            # The owner's before_redial paces redials; the session's own
            # retry delay would add to its backoff.
            limits=(
                Limits(retry_delay=0.0)
                if self.before_redial is not None
                else None
            ),
        )
        return ContinuingStream(
            session,
            sample_rate=self.sample_rate,
            channels=self.channels,
            on_event=self._on_stream_event,
            on_end=self._on_stream_end,
        )

    async def _dial(
        self, configure: str, key: str, cancelled: Callable[[], bool]
    ) -> tuple[ClientWebSocketResponse, dict[str, Any]]:
        """Open the next session of a continuing stream: DialRefused when
        the Router answered with an error, DialUnknown when it may or may not
        have started the request, DialCancelled when the stream was closed
        before the configure went out."""
        if self._closing:
            raise self._cancel_dial()
        # Says how the latest dial ended: an earlier refusal is no answer now.
        self._refused = False
        if self.before_redial is not None:
            try:
                await self.before_redial()
            except DialCancelled:
                raise self._cancel_dial() from None
        connection: ClientConnection | None = None

        async def establish() -> tuple[ClientWebSocketResponse, dict]:
            nonlocal connection
            if self._closing:
                raise self._cancel_dial()
            connection = await self._open_socket(key)
            if cancelled() or self._closing:
                # No configure went out, so no session started.
                raise self._cancel_dial()
            await connection.send(configure)
            raw = await connection.recv()
            try:
                event = json.loads(raw) if isinstance(raw, str) else None
            except ValueError:
                event = None
            if not isinstance(event, dict):
                raise DialUnknown()
            if event.get("type") == "error":
                error = event.get("error")
                error = error if isinstance(error, dict) else {}
                retryable = error.get("retryable") is True
                code = _safe_code(error.get("code"))
                self._refused = _gives_up(code, retryable)
                raise DialRefused(code, retryable)
            if (
                event.get("type") != "session.ready"
                or not isinstance(event.get("request_id"), str)
                or not event["request_id"]
            ):
                raise DialUnknown()
            if not isinstance(event.get("route"), dict):
                event["route"] = {}
            return ClientWebSocketResponse(connection), event

        try:
            return await asyncio.wait_for(establish(), self.ready_timeout_sec)
        except BaseException as error:
            if connection is not None:
                try:
                    await connection.close()
                except Exception:
                    pass
            if isinstance(error, InvalidStatus):
                refusal = _upgrade_error(error)
                if refusal.code == "relay_error" and refusal.retryable:
                    # A 5xx without a Router envelope proves nothing about
                    # the request behind it.
                    raise DialUnknown() from None
                self._refused = _gives_up(refusal.code, refusal.retryable)
                raise DialRefused(
                    _safe_code(refusal.code), refusal.retryable
                ) from None
            if isinstance(
                error,
                (
                    OSError,
                    asyncio.TimeoutError,
                    TimeoutError,
                    WebSocketException,
                ),
            ):
                raise DialUnknown() from None
            raise

    async def send_audio(self, audio: bytes) -> None:
        if not self.is_ready or self._ws is None:
            raise SpekoRouterError(
                "relay_error", "Speko ASR session is not ready", retryable=True
            )
        if self.stream is not None:
            stream = self.stream
            try:
                await stream.send_audio(audio)
            except GatewayError as error:
                raise await self._stream_failure(error) from error
            if self.plain_like:
                if not stream.live:
                    # The write failed or timed out, which on a plain
                    # socket raises: later audio waits for a new session.
                    raise SpekoRouterError(
                        "relay_error",
                        "Speko ASR session send failed",
                        retryable=True,
                    )
        else:
            await self._ws.send(audio)
        if audio:
            self._audio_since_commit = True

    async def _stream_failure(self, error: GatewayError) -> SpekoRouterError:
        """The error for a send or commit the continuing stream refused. A
        stream that failed closes its session before its reader reports why:
        wait for that report, so the stream ends with its real cause (an
        account refusal is fatal) rather than with a plain closed session."""
        stream = self.stream
        reader = stream.reader if stream is not None else None
        if (
            reader is not None
            and not self._closing
            and reader is not asyncio.current_task()
        ):
            try:
                await asyncio.wait_for(asyncio.shield(reader), timeout=3.0)
            except (asyncio.TimeoutError, Exception):
                pass
        return self._failure or _stream_error(error)

    async def commit(self, context: Any = None) -> None:
        """Finalize the audio sent since the last commit.

        Returns when the Router answers this commit. A provider final that
        arrives first does not show where its audio ends, so any audio sent
        since the last commit is committed and its own answer awaited.

        Raises SpekoCommitTimeout when no answer came but the session is still
        usable. A Router without commit ids answers in order, so a missing
        answer would shift every later pairing: there the timeout is a plain
        SpekoRouterError, and the session must be reset. So is a timeout that
        leaves more than MAX_ABANDONED_COMMITS commits unanswered.
        """
        if not self.is_ready or self._ws is None:
            raise SpekoRouterError(
                "relay_error", "Speko ASR session is not ready", retryable=True
            )
        if not self._audio_since_commit:
            return
        if self.stream is not None and not self.plain_like:
            await self._commit_stream()
            return
        if self.stream is not None:
            # Run as a plain session: the stream logs the commit, and its
            # answer is paired here as on a plain socket.
            try:
                commit_id, answered = await self.stream.commit()
            except GatewayError as error:
                raise await self._stream_failure(error) from error
            if commit_id is None:
                raise SpekoRouterError(
                    "relay_error",
                    "Speko ASR stream sent no commit id",
                    retryable=True,
                )
            if answered.done():
                # Answered while its write was on the wire: the final went
                # out already, and this commit is over.
                self._audio_since_commit = False
                if not answered.result():
                    raise SpekoCommitTimeout(
                        "commit_unanswered",
                        "Speko ASR stream could not answer the commit",
                        retryable=True,
                    )
                return
            self.stream.ledger.forget(commit_id)
            pending = _PendingCommit(commit_id, context)
            self._pending_commits[pending.commit_id] = pending
        else:
            pending = _PendingCommit(uuid.uuid4().hex, context)
            self._pending_commits[pending.commit_id] = pending
            try:
                await self._ws.send(
                    json.dumps(
                        {
                            "type": "input.commit",
                            "commit_id": pending.commit_id,
                        },
                        separators=(",", ":"),
                    )
                )
            except BaseException:
                # Never sent, so the Router owes it no answer.
                del self._pending_commits[pending.commit_id]
                raise
        self._audio_since_commit = False
        try:
            await asyncio.wait_for(
                asyncio.shield(pending.answered),
                timeout=self.finalize_timeout_sec,
            )
        except asyncio.TimeoutError as error:
            # Stays outstanding: its late final must answer it, not the next.
            pending.abandoned = True
            abandoned = sum(
                commit.abandoned for commit in self._pending_commits.values()
            )
            if abandoned > MAX_ABANDONED_COMMITS:
                raise SpekoRouterError(
                    "request_timeout",
                    f"Speko Router left {abandoned} commits unanswered",
                    retryable=True,
                ) from error
            if self._correlated:
                raise SpekoCommitTimeout(
                    "request_timeout",
                    "Timed out waiting for a final Speko transcript",
                    retryable=True,
                ) from error
            raise SpekoRouterError(
                "request_timeout",
                "Timed out waiting for a final Speko transcript; in-order "
                "answers can no longer be paired",
                retryable=True,
            ) from error
        except asyncio.CancelledError:
            pending.abandoned = True
            raise

    async def _commit_stream(self) -> None:
        """Commit through the continuing stream, which keeps the commit in its
        log so a replay sends it again in its place. A commit that is not
        answered in time, or that the stream could not answer, is over: its
        finalize ends, and a late answer is a plain final."""
        assert self.stream is not None
        stream = self.stream
        try:
            commit_id, answered = await stream.commit()
        except GatewayError as error:
            raise await self._stream_failure(error) from error
        self._audio_since_commit = False
        try:
            ok = await asyncio.wait_for(
                asyncio.shield(answered), timeout=self.finalize_timeout_sec
            )
        except asyncio.TimeoutError as error:
            stream.ledger.forget(commit_id)
            raise SpekoCommitTimeout(
                "request_timeout",
                "Timed out waiting for a final Speko transcript",
                retryable=True,
            ) from error
        except asyncio.CancelledError:
            stream.ledger.forget(commit_id)
            raise
        if not ok:
            raise SpekoCommitTimeout(
                "commit_unanswered",
                "Speko ASR stream could not answer the commit",
                retryable=True,
            )

    async def close(self, *, drain: bool = True) -> None:
        self._closing = True
        stream = self.stream
        if stream is not None:
            await self._close_stream(stream, drain=drain)
            return
        if self._ws is not None and self._ready:
            try:
                await self._ws.send('{"type":"session.close"}')
            except Exception:
                pass
        task = self._listener_task
        try:
            if (
                drain
                and task is not None
                and task is not asyncio.current_task()
            ):
                await asyncio.wait_for(asyncio.shield(task), timeout=2.0)
        except asyncio.TimeoutError:
            pass
        finally:
            await self._close_socket()

    async def _close_stream(
        self, stream: ContinuingStream, *, drain: bool
    ) -> None:
        if drain and not stream.recovering:
            try:
                # Sent once a replay has caught up, so the last audio is
                # answered before session.closed.
                await stream.finish()
            except Exception:
                pass
            reader = stream.reader
            if reader is not None and reader is not asyncio.current_task():
                try:
                    await asyncio.wait_for(asyncio.shield(reader), timeout=2.0)
                except (asyncio.TimeoutError, Exception):
                    pass
        # A recovering stream has no session to drain: closed now, it never
        # redials.
        self._ready = False
        await stream.aclose()
        self.usage = dict(stream.usage)
        self._ws = None

    async def _on_stream_event(self, event: dict[str, Any]) -> None:
        kind = event.get("type")
        if kind in {"session.continued", "session.restarted"}:
            self.request_id = str(event.get("request_id", ""))
            route = event.get("route")
            self.route = dict(route) if isinstance(route, dict) else {}
            assert self.stream is not None
            if not self.stream.commit_ids:
                # Later commits would go without ids, and their replays
                # could answer later finalizes: end the stream. An answer,
                # not an outage: the fresh session keeps its own attempts.
                refusal = SpekoContinuationError(
                    "commit_ids_not_echoed",
                    "Speko ASR continued session does not echo commit ids",
                    retryable=True,
                )
                refusal.refused = True
                raise refusal
        elif kind in {"usage.updated", "session.closed"}:
            self.usage = dict(event.get("usage") or {})
        elif kind == "transcript.final" and self._pending_commits:
            # Commits made while the stream ran as a plain session.
            await self._deliver_final(event)
            return
        await self.on_event(event)

    async def _on_stream_end(self, error: BaseException | None) -> None:
        stream = self.stream
        if error is not None and stream is not None and stream.ends_like_plain:
            # "auto" before covered_ms: the drop ends the stream as a plain
            # session's (_listen) does.
            failure = _plain_end_error(error, stream.socket_closed_cleanly)
            self._failure = failure
            self._ready = False
            self._fail_pending_commits(failure)
            if not self._closing or failure is not None:
                await self.on_disconnect(failure)
            return
        failure = None if error is None else _stream_error(error)
        if (
            isinstance(failure, SpekoContinuationError)
            and not isinstance(error, SpekoRouterError)
            and self._refused
        ):
            failure.as_refusal()
        self._failure = failure
        self._ready = False
        if not self._closing or failure is not None:
            await self.on_disconnect(failure)

    async def _listen(self) -> None:
        error: SpekoRouterError | None = None
        try:
            assert self._ws is not None
            async for raw in self._ws:
                if isinstance(raw, bytes):
                    raise SpekoRouterError(
                        "relay_error",
                        "Unexpected binary frame on Speko ASR session",
                        retryable=True,
                    )
                event = self._decode_text_event(raw)
                event_type = event.get("type")
                if event_type == "error":
                    error = SpekoRouterError.from_event(event)
                    break
                if event_type == "usage.updated":
                    self.usage = dict(event.get("usage", {}))
                elif event_type == "session.closed":
                    self.usage = dict(event.get("usage", {}))
                    await self.on_event(event)
                    break

                if event_type == "transcript.final":
                    await self._deliver_final(event)
                    continue
                await self.on_event(event)
        except SpekoRouterError as caught:
            error = caught
        except Exception as caught:  # pragma: no cover - transport-specific
            error = SpekoRouterError("relay_error", str(caught), retryable=True)
        finally:
            self._ready = False
            self._fail_pending_commits(error)
            if not self._closing or error is not None:
                await self.on_disconnect(error)

    async def _deliver_final(self, event: dict[str, Any]) -> None:
        """A final, paired with the commit it answers. Deliver before
        answering: the finalize must not complete ahead of its final."""
        pending = self._answered_commit(event)
        if pending is not None and pending.abandoned:
            event = {**event, LATE_COMMIT_CONTEXT: pending.context}
        await self.on_event(event)
        if pending is not None and not pending.answered.done():
            pending.answered.set_result(None)

    def _fail_pending_commits(self, error: BaseException | None) -> None:
        pending_commits = list(self._pending_commits.values())
        self._pending_commits.clear()
        for pending in pending_commits:
            if not pending.answered.done():
                pending.answered.set_exception(
                    error
                    or SpekoRouterError(
                        "relay_error",
                        "Speko ASR session closed before final transcript",
                        retryable=True,
                    )
                )

    def _answered_commit(self, event: dict[str, Any]) -> _PendingCommit | None:
        """The commit this final answers, or None for the provider's own."""
        if self._correlated:
            commit_id = event.get("commit_id")
            if commit_id is None:
                return None
            # An id that is not pending answers nothing here.
            return self._pending_commits.pop(str(commit_id), None)
        if not self._pending_commits:
            return None
        return self._pending_commits.pop(next(iter(self._pending_commits)))

    async def _close_socket(self) -> None:
        self._ready = False
        task = self._listener_task
        self._listener_task = None
        if task is not None and task is not asyncio.current_task():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        websocket, self._ws = self._ws, None
        if websocket is not None:
            try:
                await websocket.close()
            except Exception:
                pass

    @staticmethod
    def _decode_text_event(raw: str | bytes) -> dict[str, Any]:
        if not isinstance(raw, str):
            raise SpekoRouterError(
                "relay_error",
                "Expected a JSON text frame from Speko Router",
                retryable=True,
            )
        try:
            event = json.loads(raw)
        except json.JSONDecodeError as error:
            raise SpekoRouterError(
                "relay_error",
                "Speko Router returned invalid JSON",
                retryable=True,
            ) from error
        if not isinstance(event, dict):
            raise SpekoRouterError(
                "relay_error",
                "Speko Router event must be a JSON object",
                retryable=True,
            )
        return event
