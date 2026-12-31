"""One AirCaps Live-1 session: the address lookup, the start handshake, and a
reader, a dispatcher and a single writer.

All writes (audio, finalize, ping, the closing handshake) go through one FIFO,
so a finalize can never overtake the audio queued before it. The writer holds a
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

import aiohttp
from websockets.asyncio.client import ClientConnection, connect
from websockets.exceptions import ConnectionClosed, InvalidStatus

from .config import ConfigError, Session, ws_url
from .const import (
    CLOSE_TIMEOUT_S,
    CONNECT_TIMEOUT_S,
    DISPATCH_CAPACITY,
    FALLBACK_URL,
    KEEPALIVE_S,
    LOOKUP_ATTEMPTS,
    LOOKUP_TIMEOUT_S,
    READY_TIMEOUT_S,
    WRITE_DEADLINE_S,
    WRITER_CAPACITY_BYTES,
)

OnMessage = Callable[[dict[str, Any]], Awaitable[None]]
# (close code, reason, clean, vendor error code) once per connection, after
# every message before it. clean is a completed closing handshake.
OnClosed = Callable[[int | None, str, bool, str], Awaitable[None]]


class SessionRefusedError(Exception):
    """The lookup, the upgrade or the start was refused.

    `status` is the HTTP status of a refused lookup or upgrade; `code` is the
    vendor's error code and `close_code` the WebSocket close code of a refused
    start.
    """

    def __init__(
        self,
        message: str,
        *,
        status: int | None = None,
        code: str = "",
        close_code: int | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.status = status
        self.code = code
        self.close_code = close_code


async def lookup(
    session: Session, api_key: str, previous: str | None
) -> tuple[str, str]:
    """The WebSocket address to open this session on, and why it is a fallback.

    Asked before every session. A refused lookup (4xx) is final. After network
    errors or 5xx on every attempt, the last address this instance was given is
    used, then the vendor's general address; the second value says why.
    """
    if session.url:
        return session.url, ""
    headers = {"Authorization": f"Bearer {api_key}"}
    params = {"model": session.model}
    timeout = aiohttp.ClientTimeout(total=LOOKUP_TIMEOUT_S)
    failure = ""
    async with aiohttp.ClientSession(timeout=timeout) as client:
        for _ in range(LOOKUP_ATTEMPTS):
            try:
                async with client.get(
                    session.lookup_url,
                    headers=headers,
                    params=params,
                    allow_redirects=False,
                ) as response:
                    if response.status >= 500:
                        failure = f"lookup HTTP {response.status}"
                        continue
                    body = await response.json(content_type=None)
                    if response.status != 200:
                        raise SessionRefusedError(
                            _vendor_message(
                                body, f"lookup HTTP {response.status}"
                            ),
                            status=response.status,
                            code=_vendor_code(body),
                        )
                    try:
                        return (
                            ws_url((body or {}).get("websocket_url") or ""),
                            "",
                        )
                    except (AttributeError, ConfigError) as e:
                        failure = f"lookup answer unusable: {e}"
            except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as e:
                failure = f"lookup failed: {type(e).__name__}"
    return previous or FALLBACK_URL, failure


def _vendor_code(body: Any) -> str:
    if isinstance(body, dict):
        error = body.get("error")
        if isinstance(error, dict):
            return str(error.get("code") or "")
        return str(body.get("code") or error or "")
    return ""


def _vendor_message(body: Any, default: str) -> str:
    if isinstance(body, dict):
        error = body.get("error")
        if isinstance(error, dict) and error.get("message"):
            return str(error["message"])
        if body.get("message"):
            return str(body["message"])
    return default


class _Closed:
    def __init__(
        self, code: int | None, reason: str, clean: bool, vendor_code: str
    ) -> None:
        self.code = code
        self.reason = reason
        self.clean = clean
        self.vendor_code = vendor_code


class _NoRedirectConnect(connect):
    """`connect` that never follows a redirect.

    The client would follow one to any host. The vendor has no reason to
    redirect; the redirect is returned as the connect failure instead.
    """

    def process_redirect(self, exc: Exception) -> Exception | str:
        return exc


class AirCapsConnection:
    def __init__(
        self,
        session: Session,
        api_key: str,
        on_message: OnMessage,
        on_closed: OnClosed,
    ) -> None:
        self._session = session
        self._api_key = api_key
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
        self._vendor_code = ""
        # The session's transcript so far, rebuilt from incremental edits.
        self._text = ""
        self._inbox: asyncio.Queue[dict[str, Any] | _Closed] = asyncio.Queue()
        self._tasks: list[asyncio.Task[None]] = []
        self.url = ""
        self.ready: dict[str, Any] = {}

    async def open(self, url: str) -> None:
        """Connect, send start and wait for ready; then start reading."""
        self.url = url
        try:
            self._ws = await _NoRedirectConnect(
                url,
                additional_headers={"Authorization": f"Bearer {self._api_key}"},
                open_timeout=CONNECT_TIMEOUT_S,
                close_timeout=CLOSE_TIMEOUT_S,
                max_size=2**20,
                ping_interval=None,
            )
        except InvalidStatus as e:
            raise SessionRefusedError(
                f"HTTP {e.response.status_code} {e.response.reason_phrase}",
                status=e.response.status_code,
            ) from None
        try:
            await self._ws.send(json.dumps(self._session.start))
            self.ready = await asyncio.wait_for(
                self._await_ready(), READY_TIMEOUT_S
            )
        except BaseException:
            with contextlib.suppress(Exception):
                await self._ws.close()
            raise
        for job in (self._read(), self._dispatch(), self._write()):
            self._tasks.append(asyncio.create_task(job))

    async def _await_ready(self) -> dict[str, Any]:
        assert self._ws is not None
        while True:
            try:
                raw = await self._ws.recv()
            except ConnectionClosed as e:
                received = e.rcvd
                raise SessionRefusedError(
                    (received.reason if received else "")
                    or "closed before ready",
                    code=self._vendor_code,
                    close_code=received.code if received else None,
                ) from None
            message = _parse(raw)
            if message is None:
                continue
            kind = message.get("type")
            if kind == "ready":
                return message
            if kind == "error":
                self._vendor_code = str(message.get("code") or "")
                raise SessionRefusedError(
                    str(message.get("message") or self._vendor_code),
                    code=self._vendor_code,
                    close_code=self._ws.close_code,
                )
            # provider_status and anything else before ready is progress only.

    def is_open(self) -> bool:
        return self._ws is not None and not self._closing and not self._dead

    async def send_audio(self, data: bytes) -> bool:
        return await self._put([(data, len(data))])

    async def finalize(self, audio: bytes = b"") -> bool:
        """Queue the last audio and the finalize together, nothing between."""
        items: list[tuple[bytes | str, int]] = (
            [(audio, len(audio))] if audio else []
        )
        return await self._put([*items, (json.dumps({"type": "finalize"}), 0)])

    async def close(self, timeout: float) -> None:
        """Send what is queued, end the session with finish, and stop every task."""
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
        # Before ready no task owns the socket: close it here, which also ends
        # a handshake still waiting for ready.
        if self._ws is not None:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(self._ws.close(), timeout)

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
        """The next write; a ping when nothing was written for a while."""
        async with self._room:
            try:
                await asyncio.wait_for(
                    self._room.wait_for(
                        lambda: self._items or self._closing or self._dead,
                    ),
                    KEEPALIVE_S,
                )
            except asyncio.TimeoutError:
                return (json.dumps({"type": "ping"}), 0)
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
                await self._ws.send(json.dumps({"type": "finish"}))
                await self._ws.close(code=1000)

    async def _read(self) -> None:
        assert self._ws is not None
        clean = False
        try:
            async for raw in self._ws:
                message = _parse(raw)
                if message is None:
                    continue
                kind = message.get("type")
                if kind == "error":
                    self._vendor_code = str(message.get("code") or "")
                    self._failure = str(
                        message.get("message") or self._vendor_code
                    )
                    continue
                if kind == "transcript":
                    message = self._apply(message)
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
                _Closed(self._ws.close_code, reason, clean, self._vendor_code)
            )

    def _apply(self, message: dict[str, Any]) -> dict[str, Any]:
        """Turn an incremental transcript into one carrying the whole text."""
        if "text" in message:
            self._text = str(message.get("text") or "")
        else:
            delete = int(message.get("text_delete") or 0)
            if delete > 0:
                self._text = self._text[: max(0, len(self._text) - delete)]
            self._text += str(message.get("text_append") or "")
        return {**message, "text": self._text}

    async def _dispatch(self) -> None:
        while True:
            item = await self._inbox.get()
            if isinstance(item, _Closed):
                await self._on_closed(
                    item.code, item.reason, item.clean, item.vendor_code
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
