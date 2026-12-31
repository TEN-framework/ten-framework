#
# This file is part of TEN Framework, an open source project.
# Licensed under the Apache License, Version 2.0.
# See the LICENSE file for more information.
#
"""A local Blaze realtime transcription endpoint scripted by the test."""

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

PATH = "/v1/audio/transcriptions/realtime"


def available_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as candidate:
        candidate.bind(("127.0.0.1", 0))
        return candidate.getsockname()[1]


class MockBlazeSTT:
    def __init__(self, port: int) -> None:
        self.port = port
        # One entry per upgrade attempt, accepted or not.
        self.requests: list[dict[str, Any]] = []
        # (connection number, "audio" | "text", payload) in arrival order.
        self.events: list[tuple[int, str, Any]] = []
        # Scripted behaviour, consumed one per upgrade / connection / commit.
        self.rejections: list[int] = []
        self.on_open: list[list[dict[str, Any]] | tuple[int, str]] = []
        self.commit_replies: list[list[dict[str, Any]]] = []
        self.answer_commits = True
        self.send_ready = True
        self._accepted = 0
        self._condition = threading.Condition()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._active: Any | None = None
        self._started = threading.Event()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    @property
    def url(self) -> str:
        return f"ws://127.0.0.1:{self.port}{PATH}"

    # ---------- what was received ----------

    def query(self, index: int = -1) -> dict[str, str]:
        return self.requests[index]["query"]

    def header(self, name: str, index: int = -1) -> list[str]:
        return [
            v for k, v in self.requests[index]["headers"] if k == name.lower()
        ]

    def audio(self, connection: int | None = None) -> bytes:
        with self._condition:
            return b"".join(
                payload
                for number, kind, payload in self.events
                if kind == "audio" and connection in (None, number)
            )

    def texts(self, connection: int | None = None) -> list[dict[str, Any]]:
        with self._condition:
            return [
                payload
                for number, kind, payload in self.events
                if kind == "text" and connection in (None, number)
            ]

    @property
    def accepted(self) -> int:
        with self._condition:
            return self._accepted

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
                }
            )
            status = self.rejections.pop(0) if self.rejections else None
            self._condition.notify_all()
        if status is None:
            return None
        return connection.respond(HTTPStatus(status), "refused\n")

    async def _handle(self, websocket: Any) -> None:
        with self._condition:
            self._accepted += 1
            number = self._accepted
            self._active = websocket
            script = self.on_open.pop(0) if self.on_open else None
            self._condition.notify_all()
        if isinstance(script, tuple):
            await websocket.close(*script)
            return
        # Blaze reads an optional session.update before session.created.
        first = None
        with suppress(asyncio.TimeoutError):
            first = await asyncio.wait_for(websocket.recv(), 0.05)
        session: dict[str, Any] = {}
        if first is not None:
            await self._receive(websocket, number, first)
            if isinstance(first, str):
                session = json.loads(first).get("session") or {}
        for message in script or []:
            await websocket.send(json.dumps(message))
        if self.send_ready and script is None:
            await websocket.send(
                json.dumps({"type": "session.created", "session": session})
            )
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
            replies = None
            if message.get("type") == "input_audio.commit":
                replies = (
                    self.commit_replies.pop(0)
                    if self.commit_replies
                    else [{"type": "transcript.text.done", "text": ""}]
                )
            self._condition.notify_all()
        if replies is not None and self.answer_commits:
            for reply in replies:
                await websocket.send(json.dumps(reply))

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
            assert not self._thread.is_alive(), "mock Blaze did not stop"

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
            )
        )

    async def send(self, *messages: dict[str, Any]) -> None:
        async def send_all(websocket: Any) -> None:
            for message in messages:
                await websocket.send(json.dumps(message))

        await self._call(send_all)

    async def close(self, code: int, reason: str = "") -> None:
        await self._call(lambda websocket: websocket.close(code, reason))

    async def drop(self) -> None:
        """End the TCP connection without a closing handshake."""

        async def abort(websocket: Any) -> None:
            websocket.transport.abort()

        await self._call(abort)
