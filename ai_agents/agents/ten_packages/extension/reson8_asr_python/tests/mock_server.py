#
# This file is part of TEN Framework, an open source project.
# Licensed under the Apache License, Version 2.0.
# See the LICENSE file for more information.
#
"""A local Reson8 realtime endpoint that a test scripts from the other side."""

import asyncio
import json
import socket
import threading
from collections.abc import Callable
from contextlib import suppress
from http import HTTPStatus
from typing import Any
from urllib.parse import parse_qsl, urlsplit

import websockets


def available_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as candidate:
        candidate.bind(("127.0.0.1", 0))
        return candidate.getsockname()[1]


class MockReson8:
    def __init__(self, port: int) -> None:
        self.port = port
        # One entry per upgrade attempt, accepted or not.
        self.requests: list[dict[str, Any]] = []
        # (connection number, "audio" | "text", payload) in arrival order.
        self.events: list[tuple[int, str, Any]] = []
        # Scripted answers, consumed one per upgrade / connection / flush.
        self.rejections: list[tuple[int, str]] = []
        self.close_on_open: list[tuple[int, str]] = []
        self.replies: list[list[dict[str, Any]]] = []
        self.confirm_flushes = True
        self._accepted = 0
        self._condition = threading.Condition()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._active: Any | None = None
        self._started = threading.Event()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    @property
    def url(self) -> str:
        return f"ws://127.0.0.1:{self.port}/v1/speech-to-text/realtime"

    # ---------- what was received ----------

    def query(self, index: int = -1) -> dict[str, str]:
        return self.requests[index]["query"]

    def audio(self, connection: int | None = None) -> bytes:
        with self._condition:
            return b"".join(
                payload
                for number, kind, payload in self.events
                if kind == "audio" and connection in (None, number)
            )

    def flushes(self) -> list[tuple[int, str]]:
        with self._condition:
            return [
                (number, payload["id"])
                for number, kind, payload in self.events
                if kind == "text" and payload.get("type") == "flush_request"
            ]

    # ---------- the server ----------

    async def _process_request(self, connection: Any, request: Any) -> Any:
        parts = urlsplit(request.path)
        with self._condition:
            self.requests.append(
                {
                    "path": parts.path,
                    "query": dict(parse_qsl(parts.query)),
                    "headers": [
                        (k.lower(), v) for k, v in request.headers.raw_items()
                    ],
                },
            )
            rejection = self.rejections.pop(0) if self.rejections else None
            self._condition.notify_all()
        if rejection is None:
            return None
        status, message = rejection
        response = connection.respond(HTTPStatus(status), "")
        response.headers["X-Error-Message"] = message
        if 300 <= status < 400:
            # Back to this same endpoint, which accepts: a client that follows
            # the redirect connects.
            response.headers["Location"] = self.url
        return response

    async def _handle(self, websocket: Any) -> None:
        with self._condition:
            self._accepted += 1
            number = self._accepted
            self._active = websocket
            closing = self.close_on_open.pop(0) if self.close_on_open else None
            self._condition.notify_all()
        if closing is not None:
            await websocket.close(*closing)
            return
        with suppress(websockets.ConnectionClosed):
            async for raw in websocket:
                await self._receive(websocket, number, raw)

    async def _receive(self, websocket: Any, number: int, raw: Any) -> None:
        if isinstance(raw, bytes):
            with self._condition:
                self.events.append((number, "audio", raw))
                self._condition.notify_all()
            return
        message = json.loads(raw)
        with self._condition:
            self.events.append((number, "text", message))
            replies = self.replies.pop(0) if self.replies else []
            self._condition.notify_all()
        if message.get("type") != "flush_request":
            return
        for reply in replies:
            await websocket.send(json.dumps(reply))
        if self.confirm_flushes:
            await websocket.send(
                json.dumps(
                    {"type": "flush_confirmation", "id": message.get("id")}
                ),
            )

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
            assert not self._thread.is_alive(), "mock Reson8 did not stop"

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

    async def close(self, code: int, reason: str) -> None:
        await self._call(lambda websocket: websocket.close(code, reason))
