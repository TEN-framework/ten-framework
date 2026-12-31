#
# This file is part of TEN Framework, an open source project.
# Licensed under the Apache License, Version 2.0.
# See the LICENSE file for more information.
#
"""A local Muse Voice Transcribe realtime service that a test scripts from
the other side.

It answers the handshake with a session id, records every frame, and sends
whatever events a test asks for on the connection open at the time.
"""

import asyncio
import json
import socket
import threading
from collections.abc import Callable
from contextlib import suppress
from typing import Any
from urllib.parse import urlsplit

import websockets

SESSION_PATH = "/v1/asr/realtime"


def available_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as candidate:
        candidate.bind(("127.0.0.1", 0))
        return candidate.getsockname()[1]


class MockMuse:
    def __init__(self, port: int) -> None:
        self.port = port
        # One entry per WebSocket upgrade.
        self.requests: list[dict[str, Any]] = []
        # (connection number, "audio" | "text", payload) in arrival order.
        self.events: list[tuple[int, str, Any]] = []
        # Scripted refusals, one per handshake: (error event, close code).
        self.handshake_errors: list[tuple[dict[str, Any], int]] = []
        # Answer endStream with a final transcript and a normal close.
        self.answer_end = True
        self._accepted = 0
        self._condition = threading.Condition()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._active: Any | None = None
        self._started = threading.Event()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    @property
    def url(self) -> str:
        return f"ws://127.0.0.1:{self.port}{SESSION_PATH}"

    # ---------- what was received ----------

    def handshakes(self) -> list[dict[str, Any]]:
        with self._condition:
            return [
                payload
                for _, kind, payload in self.events
                if kind == "text" and "type" not in payload
            ]

    def audio(self, connection: int | None = None) -> bytes:
        with self._condition:
            return b"".join(
                payload
                for number, kind, payload in self.events
                if kind == "audio" and connection in (None, number)
            )

    def silence_ms(self, connection: int | None = None) -> int:
        with self._condition:
            return sum(
                len(payload) // 32
                for number, kind, payload in self.events
                if kind == "silence" and connection in (None, number)
            )

    def texts(self, kind: str) -> list[tuple[int, dict[str, Any]]]:
        with self._condition:
            return [
                (number, payload)
                for number, event, payload in self.events
                if event == "text" and payload.get("type") == kind
            ]

    @property
    def accepted(self) -> int:
        with self._condition:
            return self._accepted

    # ---------- the server ----------

    async def _process_request(self, connection: Any, request: Any) -> None:
        with self._condition:
            self.requests.append(
                {
                    "path": urlsplit(request.path).path,
                    "headers": [
                        (k.lower(), v) for k, v in request.headers.raw_items()
                    ],
                },
            )
            self._condition.notify_all()

    async def _handle(self, websocket: Any) -> None:
        with self._condition:
            self._accepted += 1
            number = self._accepted
            self._active = websocket
            self._condition.notify_all()
        with suppress(websockets.ConnectionClosed):
            async for raw in websocket:
                await self._receive(websocket, number, raw)

    async def _receive(self, websocket: Any, number: int, raw: Any) -> None:
        if isinstance(raw, bytes):
            # The extension's keep-alive is all zeros; test audio never is.
            kind = "silence" if not any(raw) else "audio"
            with self._condition:
                self.events.append((number, kind, raw))
                self._condition.notify_all()
            return
        message = json.loads(raw)
        handshake = "type" not in message
        with self._condition:
            self.events.append((number, "text", message))
            error = (
                self.handshake_errors.pop(0)
                if handshake and self.handshake_errors
                else None
            )
            self._condition.notify_all()
        if handshake:
            if error is not None:
                event, close_code = error
                await websocket.send(
                    json.dumps({"type": "error", "sessionId": "", **event})
                )
                await websocket.close(close_code, "Bad Request")
                return
            await websocket.send(json.dumps({"sessionId": f"mock/{number}"}))
        elif message.get("type") == "endStream" and self.answer_end:
            await websocket.send(
                json.dumps(
                    {
                        "type": "transcript",
                        "transcript": "",
                        "final": True,
                        "audioProcessedMs": 0,
                    }
                )
            )
            await websocket.close(1000, "No more transcript segments")

    async def _run(self) -> None:
        async with websockets.serve(
            self._handle,
            "127.0.0.1",
            self.port,
            process_request=self._process_request,
        ):
            self._loop = asyncio.get_running_loop()
            self._started.set()
            while not self._stop.is_set():
                await asyncio.sleep(0.01)

    def start(self) -> None:
        self._thread = threading.Thread(
            target=lambda: asyncio.run(self._run()), daemon=True
        )
        self._thread.start()
        assert self._started.wait(timeout=2.0)

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=2.0)
            assert not self._thread.is_alive(), "mock Muse did not stop"

    # ---------- driving it from a test ----------

    async def wait_for(
        self, predicate: Callable[[], bool], timeout: float = 0.5
    ) -> None:
        def wait() -> bool:
            with self._condition:
                return self._condition.wait_for(predicate, timeout=timeout)

        assert await asyncio.to_thread(wait), (self.requests, self.events[-5:])

    def _call(self, coroutine_factory: Callable[[Any], Any]) -> Any:
        assert self._loop is not None and self._active is not None
        return asyncio.wrap_future(
            asyncio.run_coroutine_threadsafe(
                coroutine_factory(self._active), self._loop
            ),
        )

    async def send(self, *messages: dict[str, Any]) -> None:
        async def send_all(websocket: Any) -> None:
            for message in messages:
                await websocket.send(json.dumps(message))

        await self._call(send_all)

    async def turn(
        self,
        turn_id: int,
        text: str,
        start_ms: int,
        end_ms: int,
        partials: tuple[str, ...] = (),
    ) -> None:
        """One whole vendor turn: start, partials, end and its final."""
        await self.send(
            {
                "type": "speechStart",
                "turnId": turn_id,
                "audioProcessedMs": start_ms,
            },
            *(
                {
                    "type": "transcript",
                    "transcript": partial,
                    "final": False,
                    "audioProcessedMs": end_ms,
                }
                for partial in partials
            ),
            {
                "type": "speechEnd",
                "turnId": turn_id,
                "audioProcessedMs": end_ms,
            },
            {
                "type": "speechComplete",
                "turnId": turn_id,
                "transcript": text,
                "audioProcessedMs": end_ms,
            },
        )

    async def close(self, code: int, reason: str) -> None:
        await self._call(lambda websocket: websocket.close(code, reason))
