"""One Muse Voice Transcribe session: the handshake, then a reader, a
dispatcher and a single writer.

All writes (audio, silence, the end of the stream) go through one FIFO. The
writer holds a bounded amount of audio and callers wait for room rather than
piling backlog up elsewhere. While no audio arrives it sends silence at real
time, because the vendor closes a stream that stops sending. A write that
misses its deadline, or a reader that falls too far behind, is a connection
error: the socket is closed and the owner reconnects.
"""

import asyncio
import contextlib
import json
import time
from collections import deque
from collections.abc import Awaitable, Callable
from typing import Any

from websockets.asyncio.client import ClientConnection, connect
from websockets.exceptions import ConnectionClosed, InvalidStatus

from .config import Session
from .const import (
    BYTES_PER_MS,
    CLOSE_TIMEOUT_S,
    CONNECT_TIMEOUT_S,
    DISPATCH_CAPACITY,
    READY_TIMEOUT_S,
    SILENCE_AFTER_S,
    SILENCE_CHUNK_MS,
    WRITE_DEADLINE_S,
    WRITER_CAPACITY_BYTES,
)

OnMessage = Callable[[dict[str, Any]], Awaitable[None]]
# (close code, reason, clean, vendor error type, vendor error code) once per
# connection, after every message before it. clean is a completed closing
# handshake with no vendor error.
OnClosed = Callable[[int | None, str, bool, str, str], Awaitable[None]]
# Silence written, in ms, in the order it went out between audio writes.
OnSilence = Callable[[int], None]

_SILENCE = bytes(SILENCE_CHUNK_MS * BYTES_PER_MS)
_END_STREAM = json.dumps({"type": "endStream"})


class SessionRefusedError(Exception):
    """The upgrade or the handshake was refused.

    `status` is the HTTP status of a refused upgrade; `error_type` and `code`
    are the vendor's, and `close_code` the WebSocket close code of a refused
    handshake.
    """

    def __init__(
        self,
        message: str,
        *,
        status: int | None = None,
        error_type: str = "",
        code: str = "",
        close_code: int | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.status = status
        self.error_type = error_type
        self.code = code
        self.close_code = close_code


class _Closed:
    def __init__(
        self,
        code: int | None,
        reason: str,
        clean: bool,
        error_type: str,
        error_code: str,
    ) -> None:
        self.code = code
        self.reason = reason
        self.clean = clean
        self.error_type = error_type
        self.error_code = error_code


class _NoRedirectConnect(connect):
    """`connect` that never follows a redirect.

    The client would follow one to any host, taking the API key with it. The
    vendor has no reason to redirect; the redirect is the connect failure.
    """

    def process_redirect(self, exc: Exception) -> Exception | str:
        return exc


class MuseConnection:
    def __init__(
        self,
        session: Session,
        api_key: str,
        on_message: OnMessage,
        on_closed: OnClosed,
        on_silence: OnSilence,
    ) -> None:
        self._session = session
        self._api_key = api_key
        self._on_message = on_message
        self._on_closed = on_closed
        self._on_silence = on_silence
        self._ws: ClientConnection | None = None
        self._items: deque[bytes] = deque()
        self._queued_bytes = 0
        # Writes are queued strictly in call order, also while waiting for room.
        self._next_ticket = 0
        self._serving = 0
        self._finished: set[int] = set()
        self._room = asyncio.Condition()
        self._closing = False
        self._dead = False
        self._failure = ""
        self._error_type = ""
        self._error_code = ""
        self._last_write = 0.0
        self._inbox: asyncio.Queue[dict[str, Any] | _Closed] = asyncio.Queue()
        self._tasks: list[asyncio.Task[None]] = []
        self.url = session.url
        self.session_id = ""

    async def open(self) -> None:
        """Connect, send the handshake and wait for the session id; then
        start reading and writing.
        """
        try:
            self._ws = await _NoRedirectConnect(
                self.url,
                open_timeout=CONNECT_TIMEOUT_S,
                close_timeout=CLOSE_TIMEOUT_S,
                max_size=2**20,
            )
        except InvalidStatus as e:
            raise SessionRefusedError(
                f"HTTP {e.response.status_code} {e.response.reason_phrase}",
                status=e.response.status_code,
            ) from None
        try:
            handshake = {
                **self._session.handshake,
                "authorization": {"accessToken": f"Bearer {self._api_key}"},
            }
            await self._ws.send(json.dumps(handshake))
            self.session_id = await asyncio.wait_for(
                self._await_ack(), READY_TIMEOUT_S
            )
        except BaseException:
            with contextlib.suppress(Exception):
                await self._ws.close()
            raise
        self._last_write = time.monotonic()
        for job in (self._read(), self._dispatch(), self._write()):
            self._tasks.append(asyncio.create_task(job))

    async def _await_ack(self) -> str:
        assert self._ws is not None
        while True:
            try:
                raw = await self._ws.recv()
            except ConnectionClosed as e:
                received = e.rcvd
                raise SessionRefusedError(
                    self._failure
                    or (received.reason if received else "")
                    or "closed before the session started",
                    error_type=self._error_type,
                    code=self._error_code,
                    close_code=received.code if received else None,
                ) from None
            message = _parse(raw)
            if message is None:
                continue
            if message.get("type") == "error":
                # The close that follows carries the close code.
                self._note_error(message)
                continue
            session_id = message.get("sessionId")
            if "type" not in message and isinstance(session_id, str):
                return session_id

    def _note_error(self, message: dict[str, Any]) -> None:
        self._error_type = str(message.get("errorType") or "")
        self._error_code = str(message.get("errorCode") or "")
        self._failure = str(
            message.get("message") or self._error_code or self._error_type
        )

    def is_open(self) -> bool:
        return self._ws is not None and not self._closing and not self._dead

    async def send_audio(self, data: bytes) -> bool:
        size = len(data)
        async with self._room:
            ticket = self._next_ticket
            self._next_ticket += 1
            try:
                await self._room.wait_for(
                    lambda: self._closing
                    or self._dead
                    or (ticket == self._serving and self._has_room(size)),
                )
            finally:
                self._done_waiting(ticket)
            if self._closing or self._dead:
                return False
            self._items.append(data)
            self._queued_bytes += size
            self._room.notify_all()
        return True

    async def close(self, timeout: float) -> None:
        """Send what is queued, end the stream, and stop every task.

        The vendor answers the end of the stream with its last results and a
        normal close; those still reach the owner within the timeout.
        """
        async with self._room:
            self._closing = True
            self._room.notify_all()
        with contextlib.suppress(Exception):
            await asyncio.wait_for(
                asyncio.gather(*self._tasks, return_exceptions=True),
                timeout,
            )
        for task in self._tasks:
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        # Before the session started no task owns the socket: close it here,
        # which also ends a handshake still waiting for its answer.
        if self._ws is not None:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(self._ws.close(), timeout)

    def _done_waiting(self, ticket: int) -> None:
        """Pass the turn on, also when a waiter leaves early."""
        self._finished.add(ticket)
        while self._serving in self._finished:
            self._finished.discard(self._serving)
            self._serving += 1
        self._room.notify_all()

    def _has_room(self, size: int) -> bool:
        return (
            not self._items
            or self._queued_bytes + size <= WRITER_CAPACITY_BYTES
        )

    async def _fail(self, reason: str) -> None:
        if self._dead:
            return
        self._failure = self._failure or reason
        async with self._room:
            self._dead = True
            self._room.notify_all()
        if self._ws is not None:
            self._tasks.append(asyncio.create_task(self._ws.close()))

    async def _next_item(self) -> bytes | None:
        """The next audio write; silence once none came for a while."""
        async with self._room:
            while not (self._items or self._closing or self._dead):
                quiet = time.monotonic() - self._last_write
                wait = max(0.0, SILENCE_AFTER_S - quiet)
                try:
                    await asyncio.wait_for(
                        self._room.wait_for(
                            lambda: self._items or self._closing or self._dead,
                        ),
                        wait or SILENCE_CHUNK_MS / 1000,
                    )
                except asyncio.TimeoutError:
                    if time.monotonic() - self._last_write >= SILENCE_AFTER_S:
                        return _SILENCE
            if self._dead or not self._items:
                return None
            return self._items.popleft()

    async def _write(self) -> None:
        assert self._ws is not None
        while (item := await self._next_item()) is not None:
            silence = item is _SILENCE
            if silence:
                # The owner records it before the write: results that follow
                # it are timed on a timeline that already holds it.
                self._on_silence(SILENCE_CHUNK_MS)
            try:
                await asyncio.wait_for(self._ws.send(item), WRITE_DEADLINE_S)
            except Exception as e:
                await self._fail(f"write failed: {type(e).__name__}")
                return
            # Silence goes out once per chunk length, never faster.
            self._last_write = (
                time.monotonic() - SILENCE_AFTER_S + SILENCE_CHUNK_MS / 1000
                if silence
                else time.monotonic()
            )
            if not silence:
                async with self._room:
                    self._queued_bytes -= len(item)
                    self._room.notify_all()
        if self._closing and not self._dead:
            with contextlib.suppress(Exception):
                await self._ws.send(_END_STREAM)
                # The reader waits for the vendor's normal close.

    async def _read(self) -> None:
        assert self._ws is not None
        clean = False
        try:
            async for raw in self._ws:
                message = _parse(raw)
                if message is None:
                    continue
                if message.get("type") == "error":
                    self._note_error(message)
                    continue
                if self._inbox.qsize() >= DISPATCH_CAPACITY:
                    await self._fail("dispatch backlog")
                    break
                self._inbox.put_nowait(message)
            else:
                # Iteration ends only on ConnectionClosedOK; a close we
                # started after a failure, or after a vendor error, is not clean.
                clean = not self._failure
        except ConnectionClosed:
            pass
        except Exception as e:
            await self._fail(f"read failed: {type(e).__name__}")
        finally:
            reason = self._failure or self._ws.close_reason or ""
            await self._fail(reason)
            self._inbox.put_nowait(
                _Closed(
                    self._ws.close_code,
                    reason,
                    clean,
                    self._error_type,
                    self._error_code,
                )
            )

    async def _dispatch(self) -> None:
        while True:
            item = await self._inbox.get()
            if isinstance(item, _Closed):
                await self._on_closed(
                    item.code,
                    item.reason,
                    item.clean,
                    item.error_type,
                    item.error_code,
                )
                return
            await self._on_message(item)


def _parse(raw: str | bytes) -> dict[str, Any] | None:
    if isinstance(raw, bytes):
        return None
    try:
        message = json.loads(raw)
    except ValueError:
        return None
    return message if isinstance(message, dict) else None
