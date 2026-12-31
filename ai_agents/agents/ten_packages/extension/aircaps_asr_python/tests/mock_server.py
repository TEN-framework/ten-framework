#
# This file is part of TEN Framework, an open source project.
# Licensed under the Apache License, Version 2.0.
# See the LICENSE file for more information.
#
"""A local AirCaps Live-1 service that a test scripts from the other side.

It answers the address lookup over HTTP and the session over WebSocket on one
port, like the vendor's two hosts.
"""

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
from websockets.datastructures import Headers
from websockets.http11 import Response

LOOKUP_PATH = "/v1/realtime/endpoint"
SESSION_PATH = "/v1/realtime"


def available_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as candidate:
        candidate.bind(("127.0.0.1", 0))
        return candidate.getsockname()[1]


class MockAirCaps:
    def __init__(self, port: int) -> None:
        self.port = port
        # One entry per HTTP request (lookups and upgrades).
        self.requests: list[dict[str, Any]] = []
        # (connection number, "audio" | "text", payload) in arrival order.
        self.events: list[tuple[int, str, Any]] = []
        # Scripted answers, consumed one per lookup / start / finalize.
        self.lookups: list[tuple[int, Any]] = []
        self.start_errors: list[tuple[str, int]] = []
        self.finalize_replies: list[list[dict[str, Any]]] = []
        self.answer_finalize = True
        self._accepted = 0
        self._condition = threading.Condition()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._active: Any | None = None
        self._started = threading.Event()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    @property
    def lookup_url(self) -> str:
        return f"http://127.0.0.1:{self.port}{LOOKUP_PATH}"

    @property
    def url(self) -> str:
        return f"ws://127.0.0.1:{self.port}{SESSION_PATH}"

    # ---------- what was received ----------

    def lookup_requests(self) -> list[dict[str, Any]]:
        with self._condition:
            return [r for r in self.requests if r["path"] == LOOKUP_PATH]

    def starts(self) -> list[dict[str, Any]]:
        with self._condition:
            return [
                payload
                for _, kind, payload in self.events
                if kind == "text" and payload.get("type") == "start"
            ]

    def audio(self, connection: int | None = None) -> bytes:
        with self._condition:
            return b"".join(
                payload
                for number, kind, payload in self.events
                if kind == "audio" and connection in (None, number)
            )

    def texts(self, kind: str) -> list[tuple[int, dict[str, Any]]]:
        with self._condition:
            return [
                (number, payload)
                for number, event, payload in self.events
                if event == "text" and payload.get("type") == kind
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
            self._condition.notify_all()
            if parts.path != LOOKUP_PATH:
                return None
            status, body = (
                self.lookups.pop(0)
                if self.lookups
                else (
                    200,
                    {"websocket_url": self.url, "model": "aircaps-live-1"},
                )
            )
        payload = json.dumps(body).encode()
        return Response(
            status,
            HTTPStatus(status).phrase,
            Headers(
                [
                    ("Content-Type", "application/json"),
                    ("Content-Length", str(len(payload))),
                    ("Connection", "close"),
                ]
            ),
            payload,
        )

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
            with self._condition:
                self.events.append((number, "audio", raw))
                self._condition.notify_all()
            return
        message = json.loads(raw)
        kind = message.get("type")
        with self._condition:
            self.events.append((number, "text", message))
            error = (
                self.start_errors.pop(0)
                if kind == "start" and self.start_errors
                else None
            )
            replies = (
                self.finalize_replies.pop(0)
                if kind == "finalize" and self.finalize_replies
                else []
            )
            self._condition.notify_all()
        if kind == "start":
            if error is not None:
                code, close_code = error
                await websocket.send(
                    json.dumps({"type": "error", "code": code, "message": code})
                )
                await websocket.close(close_code, code)
                return
            await websocket.send(
                json.dumps({"type": "provider_status", "message": "Ready"})
            )
            await websocket.send(
                json.dumps({"type": "ready", "model": "aircaps-live-1"})
            )
        elif kind == "finalize":
            for reply in replies:
                await websocket.send(json.dumps(reply))
            if self.answer_finalize:
                await websocket.send(
                    json.dumps(
                        {
                            "type": "transcript",
                            "text_delete": 0,
                            "text_append": "",
                            "is_final": True,
                        }
                    ),
                )
        elif kind == "ping":
            await websocket.send(json.dumps({"type": "pong"}))
        elif kind == "finish":
            await websocket.send(json.dumps({"type": "finished"}))
            await websocket.close(1000)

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
            assert not self._thread.is_alive(), "mock AirCaps did not stop"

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

    async def transcript(
        self, append: str, final: bool = False, delete: int = 0, **extra: Any
    ) -> None:
        await self.send(
            {
                "type": "transcript",
                "text_delete": delete,
                "text_append": append,
                "is_final": final,
                **extra,
            }
        )

    async def close(self, code: int, reason: str) -> None:
        await self._call(lambda websocket: websocket.close(code, reason))
