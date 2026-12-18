#
# This file is part of TEN Framework, an open source project.
# Licensed under the Apache License, Version 2.0.
# See the LICENSE file for more information.
#
"""A local Blaze realtime speech endpoint scripted by the test."""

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

PATH = "/v1/audio/speech/realtime"
# 10 ms of 24 kHz PCM16 per frame by default.
FRAME = b"\x01\x00" * 240


def available_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as candidate:
        candidate.bind(("127.0.0.1", 0))
        return candidate.getsockname()[1]


class MockBlazeTTS:
    def __init__(self, port: int) -> None:
        self.port = port
        # One entry per upgrade attempt, accepted or not.
        self.requests: list[dict[str, Any]] = []
        # (connection number, message) for every text frame received.
        self.messages: list[tuple[int, dict[str, Any]]] = []
        # Scripted behaviour, consumed one per upgrade / connection / flush.
        self.rejections: list[int] = []
        self.on_open: list[list[dict[str, Any]]] = []
        self.append_replies: list[list[dict[str, Any]]] = []
        # Audio frames spoken for each flush, after flush_delay_s.
        self.flush_audio: list[bytes] = [FRAME, FRAME, FRAME]
        self.flush_delay_s = 0.0
        self.answer_flush = True
        # Audio sent per flush, in arrival order.
        self.spoken: list[bytes] = []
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

    def query(self, index: int = -1) -> dict[str, str]:
        return self.requests[index]["query"]

    def header(self, name: str, index: int = -1) -> list[str]:
        return [
            v for k, v in self.requests[index]["headers"] if k == name.lower()
        ]

    def received(self, connection: int | None = None) -> list[dict[str, Any]]:
        with self._condition:
            return [
                message
                for number, message in self.messages
                if connection in (None, number)
            ]

    def appended(self) -> list[str]:
        return [
            m["text"]
            for m in self.received()
            if m.get("type") == "input_text.append"
        ]

    def flushes(self) -> int:
        return sum(
            1 for m in self.received() if m.get("type") == "input_text.flush"
        )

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
        if script is not None:
            for message in script:
                await websocket.send(json.dumps(message))
            await websocket.close(1008, "refused")
            return
        await websocket.send(
            json.dumps({"type": "session.created", "session": {}})
        )
        with suppress(websockets.ConnectionClosed):
            async for raw in websocket:
                message = json.loads(raw)
                with self._condition:
                    self.messages.append((number, message))
                    replies = None
                    if (
                        message.get("type") == "input_text.append"
                        and self.append_replies
                    ):
                        replies = self.append_replies.pop(0)
                    self._condition.notify_all()
                for reply in replies or []:
                    await websocket.send(json.dumps(reply))
                if (
                    message.get("type") == "input_text.flush"
                    and self.answer_flush
                ):
                    await self._speak(websocket)

    async def _speak(self, websocket: Any) -> None:
        if self.flush_delay_s:
            await asyncio.sleep(self.flush_delay_s)
        await websocket.send(json.dumps({"type": "speech.started"}))
        await websocket.send(
            json.dumps(
                {
                    "type": "speech.audio.started",
                    "format": "pcm",
                    "sample_rate": 24000,
                }
            )
        )
        for frame in self.flush_audio:
            await websocket.send(frame)
        with self._condition:
            self.spoken.append(b"".join(self.flush_audio))
            self._condition.notify_all()
        await websocket.send(json.dumps({"type": "speech.audio.done"}))
        await websocket.send(
            json.dumps({"type": "speech.done", "status": "completed"})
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
            assert not self._thread.is_alive(), "mock Blaze did not stop"

    # ---------- driving it from a test ----------

    async def wait_for(
        self, predicate: Callable[[], bool], timeout: float = 0.5
    ) -> None:
        def wait() -> bool:
            with self._condition:
                return self._condition.wait_for(predicate, timeout=timeout)

        assert await asyncio.to_thread(wait), (
            self.requests,
            self.messages[-5:],
        )

    @property
    def socket(self) -> Any:
        """The latest accepted socket, to keep a handle on it."""
        with self._condition:
            return self._active

    def _call(
        self, coroutine_factory: Callable[[Any], Any], websocket: Any = None
    ) -> Any:
        target = websocket if websocket is not None else self.socket
        assert self._loop is not None and target is not None
        return asyncio.wrap_future(
            asyncio.run_coroutine_threadsafe(
                coroutine_factory(target), self._loop
            )
        )

    async def send(
        self, *items: dict[str, Any] | bytes, websocket: Any = None
    ) -> None:
        async def send_all(target: Any) -> None:
            for item in items:
                await target.send(
                    item if isinstance(item, bytes) else json.dumps(item)
                )

        await self._call(send_all, websocket)

    async def close(self, code: int, reason: str = "") -> None:
        await self._call(lambda websocket: websocket.close(code, reason))
