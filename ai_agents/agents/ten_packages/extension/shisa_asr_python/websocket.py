#
# This file is part of TEN Framework, an open source project.
# Licensed under the Apache License, Version 2.0.
# See the LICENSE file for more information.
#
"""WebSocket client for one Shisa AI realtime ASR session."""

import asyncio
import base64
import json
from collections.abc import Awaitable, Callable
from typing import Any

from websockets.asyncio.client import ClientConnection, connect
from websockets.exceptions import ConnectionClosed, ConnectionClosedOK

MessageCallback = Callable[[dict[str, Any]], Awaitable[None]]
CloseCallback = Callable[[int, str, BaseException | None], Awaitable[None]]

# Router limit for ordinary client messages; base64 inflates audio by 4/3.
MAX_MESSAGE_BYTES = 65536
MAX_AUDIO_CHUNK = 32000  # 1 s of 16 kHz PCM16 -> ~42.7 KB of base64 JSON


def vendor_error_code(event: dict[str, Any]) -> str:
    """Return an error event's code: nested ``error.code`` first."""
    nested = event.get("error")
    if isinstance(nested, dict) and nested.get("code"):
        return str(nested["code"])
    return str(event.get("code") or "")


class SessionRejected(Exception):
    """Shisa refused the session before ``session.created``."""

    def __init__(self, event: dict[str, Any]) -> None:
        self.event = event
        self.code = vendor_error_code(event) or "error"
        super().__init__(str(event.get("message") or self.code))


class ShisaASRClient:
    """Own one realtime ASR WebSocket from handshake to close."""

    def __init__(
        self,
        url: str,
        api_key: str,
        session_update: dict[str, Any],
        on_message: MessageCallback,
        on_close: CloseCallback,
        handshake_timeout: float = 10.0,
    ) -> None:
        self.url = url
        self.api_key = api_key
        self.session_update = session_update
        self.on_message = on_message
        self.on_close = on_close
        self.handshake_timeout = handshake_timeout
        self.websocket: ClientConnection | None = None
        self.receive_task: asyncio.Task[None] | None = None
        self.connected = False
        self.session_id = ""
        self._ready: asyncio.Future[dict[str, Any]] | None = None
        self._send_lock = asyncio.Lock()
        self._closing = False
        self._handshake_task: asyncio.Future[dict[str, Any]] | None = None

    async def connect(self) -> dict[str, Any]:
        """Open the socket, configure the session and wait for it.

        One deadline covers TCP/TLS, the HTTP upgrade, ``session.update`` and
        ``session.created`` so a peer that never confirms cannot stall us.
        """
        loop = asyncio.get_running_loop()
        self._ready = loop.create_future()
        # A separate task lets close() abort a handshake that is still
        # resolving, connecting or waiting for session.created.
        task = asyncio.ensure_future(self._handshake())
        self._handshake_task = task
        try:
            done, _ = await asyncio.wait({task}, timeout=self.handshake_timeout)
            if not done:
                raise asyncio.TimeoutError("Shisa ASR handshake timed out")
            if task.cancelled():
                raise ConnectionError("Shisa ASR handshake aborted")
            return task.result()
        except BaseException:
            # Covers timeout, vendor rejection and cancellation of the
            # caller; close() cancels the handshake task when it still runs.
            await self.close(graceful=False)
            raise

    async def _handshake(self) -> dict[str, Any]:
        self.websocket = await connect(
            self.url,
            additional_headers={"Authorization": f"Bearer {self.api_key}"},
            max_size=2**20,
            ping_interval=20,
            ping_timeout=20,
            open_timeout=None,
            close_timeout=2,
        )
        await self.websocket.send(json.dumps(self.session_update))
        self.receive_task = asyncio.create_task(self._receive_loop())
        assert self._ready is not None
        return await asyncio.shield(self._ready)

    async def _receive_loop(self) -> None:
        code = 0
        reason = "closed"
        close_exception: BaseException | None = None
        websocket = self.websocket
        try:
            assert websocket is not None
            async for frame in websocket:
                if isinstance(frame, bytes):
                    continue  # the protocol only sends JSON text events
                event = json.loads(frame)
                if not isinstance(event, dict):
                    continue
                kind = event.get("type")
                if not self.connected:
                    if kind == "session.created":
                        self.connected = True
                        self.session_id = str(event.get("session_id") or "")
                        self._resolve_ready(event)
                        continue
                    if kind == "error" or str(kind).endswith(".error"):
                        self._reject_ready(SessionRejected(event))
                        continue
                await self.on_message(event)
            # Iteration ends without raising on a clean close handshake.
            protocol = websocket.protocol
            close_exception = ConnectionClosedOK(
                protocol.close_rcvd,
                protocol.close_sent,
                protocol.close_rcvd_then_sent,
            )
            received = protocol.close_rcvd
            code = received.code if received else 1000
            reason = (received.reason if received else "") or "closed"
        except ConnectionClosed as error:
            close_exception = error
            received = error.rcvd
            code = received.code if received else 1006
            reason = (received.reason if received else "") or "closed"
        except Exception as error:  # pylint: disable=broad-exception-caught
            close_exception = error
            code = -1
            reason = f"{type(error).__name__}: {error}"
        finally:
            was_connected = self.connected
            self.connected = False
            self._reject_ready(
                ConnectionError(
                    f"closed before session.created: {code} {reason}"
                )
            )
            if was_connected and not self._closing:
                await self.on_close(code, reason, close_exception)

    def _resolve_ready(self, event: dict[str, Any]) -> None:
        if self._ready is not None and not self._ready.done():
            self._ready.set_result(event)

    def _reject_ready(self, error: BaseException) -> None:
        if self._ready is not None and not self._ready.done():
            self._ready.set_exception(error)
            # Retrieve now so an unawaited rejection is never logged.
            self._ready.exception()

    async def _send(self, message: dict[str, Any]) -> None:
        async with self._send_lock:
            if self.websocket is None or not self.connected:
                raise ConnectionError("Shisa ASR session is not ready")
            await self.websocket.send(
                json.dumps(message, separators=(",", ":"))
            )

    async def send_audio(self, pcm: bytes) -> None:
        for start in range(0, len(pcm), MAX_AUDIO_CHUNK):
            chunk = pcm[start : start + MAX_AUDIO_CHUNK]
            await self._send(
                {
                    "type": "input_audio.append",
                    "audio": base64.b64encode(chunk).decode("ascii"),
                }
            )

    async def close(self, graceful: bool = True) -> None:
        """Close the session; never cancels the task that is calling it."""
        if self._closing:
            return
        self._closing = True
        handshake = self._handshake_task
        if (
            handshake is not None
            and not handshake.done()
            and handshake is not asyncio.current_task()
        ):
            handshake.cancel()
            await asyncio.gather(handshake, return_exceptions=True)
        websocket = self.websocket
        if graceful and websocket is not None and self.connected:
            try:
                await asyncio.wait_for(
                    websocket.send(json.dumps({"type": "session.close"})),
                    timeout=1.0,
                )
            except Exception:  # pylint: disable=broad-exception-caught
                pass
        self.connected = False
        if websocket is not None:
            if graceful:
                try:
                    await asyncio.wait_for(websocket.close(), timeout=2.0)
                except Exception:  # pylint: disable=broad-exception-caught
                    websocket.transport.abort()
            else:
                websocket.transport.abort()
        task = self.receive_task
        self.receive_task = None
        if task and task is not asyncio.current_task() and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        self.websocket = None
