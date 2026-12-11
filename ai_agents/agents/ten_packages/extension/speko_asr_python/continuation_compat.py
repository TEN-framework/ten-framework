"""What the vendored continuation module needs from its gateway package.

``continuation.py`` is a copy of the Speko gateway's relay continuation client,
which talks to an aiohttp WebSocket and raises the gateway's own error and
event types. This module gives it those names on top of the ``websockets``
connection this extension already uses, so the copy stays as close to its
source as possible:

- ``WSMsgType``, ``WSMessage``, ``ClientError`` and ``ClientWebSocketResponse``
  stand in for the aiohttp names it uses (it imports this module as
  ``aiohttp``).
- ``CanonicalEvent`` and ``GatewayError`` are the gateway client's types.
- ``relay_error`` turns a relay ``error`` event into a ``GatewayError``.
"""

import asyncio
import enum
import json
import re
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from typing import Any

from websockets.asyncio.client import ClientConnection
from websockets.exceptions import ConnectionClosed, ConnectionClosedOK

# The continuation module gives close() 1 s. websockets waits up to its own
# close_timeout for the closing handshake, so a peer that never answers would
# outlast that and be cancelled with the socket still open. Past this, the
# transport is aborted instead.
CLOSE_TIMEOUT_SECONDS = 0.5


class WSMsgType(enum.Enum):
    TEXT = "text"
    BINARY = "binary"
    CLOSE = "close"
    CLOSING = "closing"
    ERROR = "error"


@dataclass(frozen=True)
class WSMessage:
    type: WSMsgType
    data: Any
    extra: Any = None


class ClientError(Exception):
    """Never raised here: the adapter reports a dropped socket as a
    ConnectionError, which the continuation module catches as well."""


class ClientWebSocketResponse:
    """A websockets connection with the aiohttp calls the continuation
    module makes: send_bytes, send_json, close and async iteration."""

    def __init__(self, connection: ClientConnection) -> None:
        self._connection = connection
        self._closed_here = False
        self._send_failed = False
        # A write met the peer's completed close: clean, whatever this side
        # does with the socket afterwards.
        self._peer_closed_ok = False
        # Set when the peer ended the socket with a complete close handshake
        # (ConnectionClosedOK) before this side closed it or failed a write.
        self.clean_close = False

    async def send_bytes(self, data: bytes) -> None:
        await self._send(data)

    async def _send(self, data: bytes) -> None:
        try:
            await self._connection.send(data)
        except ConnectionClosed as error:
            # A peer's completed close met by this write is still clean.
            if isinstance(error, ConnectionClosedOK):
                self._peer_closed_ok = True
            else:
                self._send_failed = True
            raise ConnectionResetError("Speko ASR socket closed") from error

    async def send_json(self, value: Any) -> None:
        try:
            await self._connection.send(
                json.dumps(value, separators=(",", ":"))
            )
        except ConnectionClosed as error:
            # A peer's completed close met by this write is still clean.
            if isinstance(error, ConnectionClosedOK):
                self._peer_closed_ok = True
            else:
                self._send_failed = True
            raise ConnectionResetError("Speko ASR socket closed") from error

    async def close(self) -> None:
        """Close within CLOSE_TIMEOUT_SECONDS; past it, or when cancelled,
        abort the transport so the reader sees the socket end."""
        self._closed_here = True
        closing = asyncio.ensure_future(self._connection.close())
        try:
            await asyncio.wait_for(
                asyncio.shield(closing), CLOSE_TIMEOUT_SECONDS
            )
        except (asyncio.TimeoutError, TimeoutError):
            self._abort()
        except asyncio.CancelledError:
            self._abort()
            raise
        except Exception:
            self._abort()

    def _abort(self) -> None:
        transport = getattr(self._connection, "transport", None)
        if transport is not None:
            transport.abort()

    def __aiter__(self) -> AsyncIterator[WSMessage]:
        return self._messages()

    async def _messages(self) -> AsyncIterator[WSMessage]:
        clean = True
        try:
            async for raw in self._connection:
                if isinstance(raw, str):
                    yield WSMessage(WSMsgType.TEXT, raw)
                else:
                    yield WSMessage(WSMsgType.BINARY, raw)
        except ConnectionClosedOK:
            pass
        except ConnectionClosed:
            clean = False
        self.clean_close = self._peer_closed_ok or (
            clean and not self._closed_here and not self._send_failed
        )
        # A clean or broken close alike ends the session's socket.
        yield WSMessage(WSMsgType.CLOSE, None)


@dataclass(frozen=True)
class CanonicalEvent:
    type: str
    data: dict[str, Any] = field(default_factory=dict)


class GatewayError(RuntimeError):
    def __init__(
        self,
        message: str,
        *,
        code: str = "",
        source: str = "",
        retryable: bool = True,
        request_id: str = "",
        status: int | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.source = source
        self.retryable = retryable
        self.request_id = request_id
        self.status = status
        # The relay's own retry hint (relay_speech._error sets it on relay
        # errors): what the continuation module reads to dial again.
        self.relay_retryable = False


def relay_error(payload: dict[str, Any]) -> GatewayError:
    """A relay ``error`` event as a GatewayError (relay_speech._error)."""
    value = payload.get("error", payload)
    value = value if isinstance(value, dict) else {}
    code = value.get("code", "")
    # Only the Router's closed code set passes (as relay_speech._error): the
    # code reaches logs, so unknown text never does.
    from .continuation import (
        _RELAY_CODES,
    )  # pylint: disable=import-outside-toplevel

    if not isinstance(code, str) or code not in _RELAY_CODES:
        code = ""
    request_id = value.get("request_id", "")
    if not isinstance(request_id, str) or not re.fullmatch(
        r"[!-~]{1,256}", request_id
    ):
        request_id = ""
    # Never the Router's own message: it is not ours to log.
    error = GatewayError(
        "Relay speech request failed",
        code=code,
        source="relay",
        request_id=request_id,
        retryable=value.get("retryable") is True,
    )
    # The relay's own hint, which the continuation module reads to decide on
    # a new session (relay_speech._error sets the same attribute).
    error.relay_retryable = value.get("retryable") is True
    return error
