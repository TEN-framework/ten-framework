#
# This file is part of TEN Framework, an open source project.
# Licensed under the Apache License, Version 2.0.
# See the LICENSE file for more information.
#
"""One Blaze realtime transcription WebSocket.

Audio goes up as binary frames and control messages as JSON text; Blaze
answers with JSON events only. The optional session.update must be the first
frame of the socket: Blaze refuses it once audio or any other message has
been processed (`session_already_started`), so it is sent as soon as the
upgrade completes, before session.created is read.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
from collections.abc import Awaitable, Callable
from typing import Any

import websockets
from websockets.exceptions import ConnectionClosed, InvalidStatus

from .config import Session

CONNECT_TIMEOUT_S = 10.0
CLOSE_TIMEOUT_S = 2.0
SEND_TIMEOUT_S = 5.0
# The upgrade can succeed with no session.created after it; without a bound
# the connection would stay unready, holding audio, with nothing reported.
SESSION_CREATED_TIMEOUT_S = 10.0

OnMessage = Callable[[dict[str, Any]], Awaitable[None]]
# (close code, reason, clean) once per connection, after every message.
# clean means the closing handshake completed (ConnectionClosedOK).
OnClosed = Callable[[int | None, str, bool], Awaitable[None]]


class ConnectRejectedError(Exception):
    """The WebSocket upgrade was refused with an HTTP status."""

    def __init__(self, status: int, message: str) -> None:
        super().__init__(f"HTTP {status}: {message}")
        self.status = status
        self.message = message


class BlazeSTTConnection:
    def __init__(
        self,
        session: Session,
        on_message: OnMessage,
        on_closed: OnClosed,
    ) -> None:
        self._session = session
        self._on_message = on_message
        self._on_closed = on_closed
        self._ws: Any = None
        self._reader: asyncio.Task[None] | None = None
        self._closing = False
        self._failed = ""
        self._session_created = asyncio.Event()
        self._watchdog: asyncio.Task[None] | None = None

    async def open(self) -> None:
        try:
            self._ws = await websockets.connect(
                self._session.full_url(),
                additional_headers=self._session.headers,
                open_timeout=CONNECT_TIMEOUT_S,
                close_timeout=CLOSE_TIMEOUT_S,
                max_size=2**20,
            )
        except InvalidStatus as e:
            response = e.response
            raise ConnectRejectedError(
                response.status_code, response.reason_phrase or ""
            ) from None
        if self._session.session_update:
            await self._ws.send(
                json.dumps(
                    {
                        "type": "session.update",
                        "session": self._session.session_update,
                    }
                )
            )
        self._reader = asyncio.create_task(self._read())
        self._watchdog = asyncio.create_task(self._expect_session_created())

    async def _expect_session_created(self) -> None:
        """Fail the connection if Blaze never sends session.created."""
        with contextlib.suppress(asyncio.TimeoutError):
            await asyncio.wait_for(
                self._session_created.wait(), SESSION_CREATED_TIMEOUT_S
            )
            return
        if not self.is_open():
            return  # already closing or failed; the reader reports that
        self._failed = "no session.created from Blaze"
        with contextlib.suppress(Exception):
            await self._ws.close()

    def is_open(self) -> bool:
        return self._ws is not None and not self._closing and not self._failed

    async def send_audio(self, data: bytes) -> bool:
        return await self._send(data)

    async def commit(self) -> bool:
        """Close the utterance in progress; Blaze answers transcript.text.done."""
        return await self._send(json.dumps({"type": "input_audio.commit"}))

    async def _send(self, item: bytes | str) -> bool:
        if not self.is_open():
            return False
        try:
            await asyncio.wait_for(self._ws.send(item), SEND_TIMEOUT_S)
            return True
        except Exception as e:  # the reader reports the close
            self._failed = f"send failed: {type(e).__name__}"
            with contextlib.suppress(Exception):
                await self._ws.close()
            return False

    async def close(self) -> None:
        """Close with 1000 and wait for the reader to report it."""
        self._closing = True
        if self._watchdog is not None and not self._watchdog.done():
            self._watchdog.cancel()
        if self._ws is not None:
            with contextlib.suppress(Exception):
                await self._ws.close(code=1000)
        if self._reader is not None:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(
                    asyncio.shield(self._reader), CLOSE_TIMEOUT_S + 1
                )
            if not self._reader.done():
                self._reader.cancel()
                await asyncio.gather(self._reader, return_exceptions=True)

    async def _read(self) -> None:
        clean = False
        try:
            async for raw in self._ws:
                message = _parse(raw)
                if message is not None:
                    if message.get("type") == "session.created":
                        self._session_created.set()
                    await self._on_message(message)
            # Iteration ends quietly only on ConnectionClosedOK.
            clean = not self._failed
        except ConnectionClosed:
            pass
        except Exception as e:  # pylint: disable=broad-exception-caught
            self._failed = self._failed or f"read failed: {type(e).__name__}"
        finally:
            code = self._ws.close_code
            reason = self._failed or self._ws.close_reason or ""
            self._failed = self._failed or "closed"
            await self._on_closed(code, reason, clean)


def _parse(raw: str | bytes) -> dict[str, Any] | None:
    if isinstance(raw, bytes):
        return None
    try:
        message = json.loads(raw)
    except ValueError:
        return None
    return message if isinstance(message, dict) else None
