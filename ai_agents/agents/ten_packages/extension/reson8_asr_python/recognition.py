"""One Reson8 realtime WebSocket: a reader, a dispatcher and a single writer.

All writes (audio, flush requests, the closing handshake) go through one FIFO,
so a flush can never overtake the audio queued before it. The writer holds a
bounded amount of audio and callers wait for room rather than piling backlog
up elsewhere. A write that misses its deadline, or a reader that falls too far
behind, is a connection error: the socket is closed and the owner reconnects.
"""

import asyncio
import contextlib
import json
from collections import deque
from collections.abc import Awaitable, Callable
from typing import Any

from websockets.asyncio.client import ClientConnection, connect
from websockets.exceptions import ConnectionClosed, InvalidStatus

from .config import Session
from .const import (
    CLOSE_TIMEOUT_S,
    CONNECT_TIMEOUT_S,
    DISPATCH_CAPACITY,
    WRITE_DEADLINE_S,
    WRITER_CAPACITY_BYTES,
)

OnMessage = Callable[[dict[str, Any]], Awaitable[None]]
# (close code, reason, clean) once per connection, after every message before
# it. clean is a completed closing handshake (ConnectionClosedOK).
OnClosed = Callable[[int | None, str, bool], Awaitable[None]]


class ConnectRejectedError(Exception):
    """The upgrade was refused with an HTTP status."""

    def __init__(self, status: int, message: str) -> None:
        super().__init__(f"HTTP {status}: {message}")
        self.status = status
        self.message = message


class _Closed:
    def __init__(self, code: int | None, reason: str, clean: bool) -> None:
        self.code = code
        self.reason = reason
        self.clean = clean


class _NoRedirectConnect(connect):
    """`connect` that never follows a redirect.

    The client would follow one to any host, keeping every header but
    `Authorization`, so a proxy credential such as `X-Subscription`, and then
    the caller's audio, would go wherever it points. Reson8 has no reason to
    redirect; the redirect is returned as the connect failure instead.
    """

    def process_redirect(self, exc: Exception) -> Exception | str:
        return exc


class Reson8Connection:
    def __init__(
        self,
        session: Session,
        on_message: OnMessage,
        on_closed: OnClosed,
    ) -> None:
        self._session = session
        self._on_message = on_message
        self._on_closed = on_closed
        self._ws: ClientConnection | None = None
        self._items: deque[tuple[bytes | str, int]] = deque()
        self._queued_bytes = 0
        # Writes are queued strictly in call order, also while waiting for room.
        self._next_ticket = 0
        self._serving = 0
        self._finished: set[int] = set()
        self._room = asyncio.Condition()
        self._closing = False
        self._dead = False
        self._failure = ""
        self._inbox: asyncio.Queue[dict[str, Any] | _Closed] = asyncio.Queue()
        self._tasks: list[asyncio.Task[None]] = []

    async def open(self) -> None:
        try:
            self._ws = await _NoRedirectConnect(
                self._session.full_url(),
                additional_headers=self._session.headers,
                open_timeout=CONNECT_TIMEOUT_S,
                close_timeout=CLOSE_TIMEOUT_S,
                max_size=2**20,
            )
        except InvalidStatus as e:
            response = e.response
            message = (
                response.headers.get("X-Error-Message")
                or response.reason_phrase
            )
            raise ConnectRejectedError(response.status_code, message) from None
        for job in (self._read(), self._dispatch(), self._write()):
            self._tasks.append(asyncio.create_task(job))

    def is_open(self) -> bool:
        return self._ws is not None and not self._closing and not self._dead

    async def send_audio(self, data: bytes) -> bool:
        return await self._put([(data, len(data))])

    async def flush(self, flush_id: str, audio: bytes = b"") -> bool:
        """Queue the last audio and the flush request together, nothing between."""
        request = json.dumps({"type": "flush_request", "id": flush_id})
        items: list[tuple[bytes | str, int]] = (
            [(audio, len(audio))] if audio else []
        )
        return await self._put([*items, (request, 0)])

    async def close(self, timeout: float) -> None:
        """Send what is queued, close with 1000, and stop every task."""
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

    async def _put(self, items: list[tuple[bytes | str, int]]) -> bool:
        size = sum(item_size for _, item_size in items)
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
            self._items.extend(items)
            self._queued_bytes += size
        return True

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
        self._failure = reason
        async with self._room:
            self._dead = True
            self._room.notify_all()
        if self._ws is not None:
            self._tasks.append(asyncio.create_task(self._ws.close()))

    async def _next_item(self) -> tuple[bytes | str, int] | None:
        async with self._room:
            await self._room.wait_for(
                lambda: self._items or self._closing or self._dead,
            )
            if self._dead or not self._items:
                return None
            return self._items.popleft()

    async def _write(self) -> None:
        assert self._ws is not None
        while (entry := await self._next_item()) is not None:
            item, size = entry
            try:
                await asyncio.wait_for(self._ws.send(item), WRITE_DEADLINE_S)
            except Exception as e:
                await self._fail(f"write failed: {type(e).__name__}")
                return
            async with self._room:
                self._queued_bytes -= size
                self._room.notify_all()
        if self._closing and not self._dead:
            with contextlib.suppress(Exception):
                await self._ws.close(code=1000)

    async def _read(self) -> None:
        assert self._ws is not None
        clean = False
        try:
            async for raw in self._ws:
                message = _parse(raw)
                if message is None:
                    continue
                if self._inbox.qsize() >= DISPATCH_CAPACITY:
                    await self._fail("dispatch backlog")
                    break
                self._inbox.put_nowait(message)
            else:
                # Iteration ends only on ConnectionClosedOK; a close we
                # started after a failure is not a clean one.
                clean = not self._failure
        except ConnectionClosed:
            pass
        except Exception as e:
            await self._fail(f"read failed: {type(e).__name__}")
        finally:
            await self._fail("")
            code = self._ws.close_code
            self._inbox.put_nowait(
                _Closed(code, self._failure or self._close_reason(), clean)
            )

    def _close_reason(self) -> str:
        assert self._ws is not None
        return self._ws.close_reason or ""

    async def _dispatch(self) -> None:
        while True:
            item = await self._inbox.get()
            if isinstance(item, _Closed):
                await self._on_closed(item.code, item.reason, item.clean)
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
