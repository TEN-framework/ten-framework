#
# This file is part of TEN Framework, an open source project.
# Licensed under the Apache License, Version 2.0.
# See the LICENSE file for more information.
#
"""One Blaze realtime speech WebSocket.

Text goes up as `input_text.append` and `input_text.flush`; Blaze answers
with JSON events and binary PCM frames. In stream mode Blaze speaks each
sentence once it is complete, and the flush speaks the rest and ends the
utterance with `speech.done`. There is no cancel event: queued synthesis can
only be abandoned by closing the socket.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import time
from collections.abc import Awaitable, Callable
from typing import Any

import websockets
from websockets.exceptions import ConnectionClosed, InvalidStatus

from .config import BlazeTTSConfig

CONNECT_TIMEOUT_S = 10.0
CLOSE_TIMEOUT_S = 2.0
SEND_TIMEOUT_S = 5.0

OnEvent = Callable[[dict[str, Any]], Awaitable[None]]
OnAudio = Callable[[bytes, float], Awaitable[None]]
# (close code, reason, clean) once per connection, after every message.
OnClosed = Callable[[int | None, str, bool], Awaitable[None]]


class BlazeTTSError(Exception):
    """Blaze refused the connection or a request."""

    def __init__(self, kind: str, code: str, message: str) -> None:
        super().__init__(f"{kind or 'error'} {code}: {message}")
        self.kind = kind
        self.code = code
        self.message = message


def vendor_error(message: dict[str, Any]) -> BlazeTTSError:
    error = message.get("error")
    if not isinstance(error, dict):
        error = {"message": str(error or message.get("message") or "")}
    kind = str(error.get("type") or "")
    return BlazeTTSError(
        kind,
        str(error.get("code") or kind or "error"),
        str(error.get("message") or "Blaze error"),
    )


class BlazeTTSClient:
    def __init__(
        self,
        config: BlazeTTSConfig,
        on_event: OnEvent,
        on_audio: OnAudio,
        on_closed: OnClosed,
    ) -> None:
        self._config = config
        self._on_event = on_event
        self._on_audio = on_audio
        self._on_closed = on_closed
        self._ws: Any = None
        self._reader: asyncio.Task[None] | None = None
        self._closing = False
        self._failed = ""

    async def open(self) -> None:
        """Connect and wait for session.created; raise BlazeTTSError if refused."""
        try:
            self._ws = await websockets.connect(
                self._config.full_url(),
                additional_headers=self._config.request_headers(),
                open_timeout=CONNECT_TIMEOUT_S,
                close_timeout=CLOSE_TIMEOUT_S,
                max_size=2**24,
            )
        except InvalidStatus as e:
            response = e.response
            raise BlazeTTSError(
                "http_error",
                str(response.status_code),
                response.reason_phrase or f"HTTP {response.status_code}",
            ) from None
        try:
            while True:
                raw = await asyncio.wait_for(self._ws.recv(), CONNECT_TIMEOUT_S)
                message = _parse(raw)
                if message is None:
                    continue
                if message.get("type") == "session.created":
                    break
                if message.get("type") == "error":
                    raise vendor_error(message)
        except BaseException:
            with contextlib.suppress(Exception):
                await self._ws.close()
            raise
        self._reader = asyncio.create_task(self._read())

    def is_open(self) -> bool:
        return self._ws is not None and not self._closing and not self._failed

    async def append(self, text: str) -> bool:
        return await self._send({"type": "input_text.append", "text": text})

    async def flush(self) -> bool:
        """Speak the rest of the text; Blaze answers speech.done."""
        return await self._send({"type": "input_text.flush"})

    async def _send(self, message: dict[str, Any]) -> bool:
        if not self.is_open():
            return False
        try:
            await asyncio.wait_for(
                self._ws.send(json.dumps(message, ensure_ascii=False)),
                SEND_TIMEOUT_S,
            )
            return True
        except Exception as e:  # the reader reports the close
            self._failed = f"send failed: {type(e).__name__}"
            with contextlib.suppress(Exception):
                await self._ws.close()
            return False

    async def close(self) -> None:
        """Close with 1000 and wait for the reader to report it."""
        self._closing = True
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
                if isinstance(raw, bytes):
                    # Stamped on arrival: the first one ends the TTFB interval.
                    if raw:
                        await self._on_audio(raw, time.monotonic())
                    continue
                message = _parse(raw)
                if message is not None:
                    await self._on_event(message)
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
