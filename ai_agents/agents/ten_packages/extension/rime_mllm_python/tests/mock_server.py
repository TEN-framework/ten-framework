#
# This file is part of TEN Framework, an open source project.
# Licensed under the Apache License, Version 2.0.
# See the LICENSE file for more information.
#
"""A local Prism: a real WebSocket server a test scripts from the other side."""

import asyncio
import base64
import json
import threading
import time
from collections.abc import Callable

from aiohttp import WSMsgType, web


class MockPrism:
    def __init__(self) -> None:
        self.url = ""
        self.events: list[dict] = []
        self.audio = bytearray()
        # When each append arrived, and its audio, in order.
        self.appends: list[tuple[float, bytes]] = []
        self.headers: list[list[tuple[str, str]]] = []
        # Per connection, in turn: an HTTP status to refuse the upgrade with.
        self.refusals: list[int | None] = []
        # Per connection, in turn: where to redirect the upgrade to.
        self.redirects: list[str | None] = []
        # Per connection, in turn: an error answering the first session.update.
        self.setup_errors: list[dict | None] = []
        # What conversation.item.truncated says Prism kept.
        self.kept_text: str | None = None
        # Items refused once, by text (a call by its name), with the code.
        self.refused_items: dict[str, str] = {}
        # Event types answered by nothing: the test answers them itself.
        self.manual: set[str] = set()
        # How many connections, from the next, upgrade and then say nothing.
        self.silent = 0
        self.connections = 0
        self.open_connections = 0
        self._ws: web.WebSocketResponse | None = None
        self._loop = asyncio.new_event_loop()
        self._started = threading.Event()
        self._thread = threading.Thread(target=self._serve, daemon=True)

    def __enter__(self) -> "MockPrism":
        self._thread.start()
        assert self._started.wait(5)
        return self

    def __exit__(self, *_: object) -> None:
        self._loop.call_soon_threadsafe(self._loop.stop)
        self._thread.join(2)

    def _serve(self) -> None:
        asyncio.set_event_loop(self._loop)
        self._loop.run_until_complete(self._start())
        self._loop.run_forever()

    async def _start(self) -> None:
        app = web.Application()
        app.router.add_get("/", self._handle)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        sockets = site._server.sockets  # type: ignore[union-attr]
        port = sockets[0].getsockname()[1]
        self.url = f"ws://127.0.0.1:{port}/"
        self._started.set()

    async def _handle(self, request: web.Request) -> web.StreamResponse:
        self.connections += 1
        self.headers.append(list(request.headers.items()))
        redirect = self.redirects.pop(0) if self.redirects else None
        if redirect:
            raise web.HTTPTemporaryRedirect(redirect)
        refusal = self.refusals.pop(0) if self.refusals else None
        if refusal:
            return web.Response(status=refusal, text="refused")
        ws = web.WebSocketResponse(max_msg_size=0)
        await ws.prepare(request)
        self._ws = ws
        self.open_connections += 1
        session = f"sess_{self.connections}"
        if self.silent:
            self.silent -= 1
        else:
            await ws.send_json(
                {"type": "session.created", "session": {"id": session}}
            )
        try:
            async for frame in ws:
                if frame.type == WSMsgType.TEXT:
                    await self._answer(ws, json.loads(frame.data), session)
        finally:
            self.open_connections -= 1
        return ws

    async def _answer(
        self, ws: web.WebSocketResponse, event: dict, session: str
    ) -> None:
        kind = event["type"]
        if kind == "input_audio_buffer.append":
            chunk = base64.b64decode(event["audio"])
            self.audio.extend(chunk)
            self.appends.append((time.monotonic(), chunk))
            return
        first = not [
            e for e in self.of_type(kind) if e.get("_session") == session
        ]
        self.events.append(event | {"_session": session})
        if kind in self.manual:
            return
        eid = event.get("event_id")
        if kind == "session.update" and first:
            error = self.setup_errors.pop(0) if self.setup_errors else None
            if error:
                await ws.send_json(refused(eid, **error))
                return
            await ws.send_json(
                {
                    "type": "session.updated",
                    "prism_request_event_id": eid,
                    "session": {
                        "id": session,
                        "request_id": "r",
                        "version": "v",
                    },
                },
            )
            await ws.send_json({"type": "prism.typed_input.ready"})
        elif kind == "conversation.item.create" and (
            code := self.refused_items.pop(
                str(event["item"].get("text") or event["item"].get("name")),
                None,
            )
        ):
            await ws.send_json(refused(eid, code))
        elif kind == "conversation.item.create":
            await ws.send_json(
                {
                    "type": "conversation.item.created",
                    "prism_request_event_id": eid,
                    "item": {"id": f"item_{len(self.events)}", **_kind(event)},
                },
            )
        elif kind == "conversation.item.truncate":
            ack = {
                "type": "conversation.item.truncated",
                "item_id": event["item_id"],
            }
            if self.kept_text is not None:
                ack["prism_kept_text"] = self.kept_text
            await ws.send_json(ack | {"audio_end_ms": event["audio_end_ms"]})

    async def say(self, *events: dict) -> None:
        async def send() -> None:
            assert self._ws is not None
            for event in events:
                await self._ws.send_json(event)

        await asyncio.wrap_future(
            asyncio.run_coroutine_threadsafe(send(), self._loop)
        )

    async def say_raw(self, text: str) -> None:
        async def send() -> None:
            assert self._ws is not None
            await self._ws.send_str(text)

        await asyncio.wrap_future(
            asyncio.run_coroutine_threadsafe(send(), self._loop)
        )

    async def drop(self) -> None:
        async def close() -> None:
            assert self._ws is not None
            await self._ws.close()

        await asyncio.wrap_future(
            asyncio.run_coroutine_threadsafe(close(), self._loop),
        )

    def of_type(self, kind: str) -> list[dict]:
        return [e for e in self.events if e["type"] == kind]

    def requests(self, cause: str) -> list[dict]:
        return [
            e
            for e in self.of_type("response.create")
            if e["response"]["metadata"]["prism_cause"] == cause
        ]

    async def until(
        self, condition: Callable[[], object], timeout: float = 1.0
    ) -> None:
        deadline = time.monotonic() + timeout
        while not condition():
            assert time.monotonic() < deadline, self.events
            await asyncio.sleep(0.01)


def _kind(event: dict) -> dict:
    item = event["item"]
    return {"type": item["type"], "call_id": item.get("call_id")}


def refused(
    event_id: str | None, code: str, scope: str = "event", **extra
) -> dict:
    return {
        "type": "error",
        "error": {
            "type": "invalid_request_error",
            "code": code,
            "message": "PRIVATE TEXT",
            "param": extra.get("param"),
            "event_id": event_id,
            "correlation_id": "corr_1",
            "scope": scope,
            "owner": {"kind": scope, **extra.get("owner", {})},
        },
    }


def pcm(seconds: float) -> bytes:
    return b"\x01\x00" * int(24000 * seconds)


def reply(
    rid: str,
    text: str,
    seconds: float,
    *,
    answers: list[str] | None = None,
    request: str | None = None,
    end: bool = True,
    calls: list[tuple[str, str]] | None = None,
) -> list[dict]:
    """One Prism reply, as Prism sends it. `calls` are (call_id, name)."""
    item = f"msg_{rid}"
    base = {
        "response_id": rid,
        "item_id": item,
        "output_index": 0,
        "content_index": 0,
    }
    created = {
        "type": "response.created",
        "response": {"id": rid, "prism_input_item_ids": answers or []},
    }
    if request:
        created["prism_request_event_id"] = request
    events = [
        created,
        {
            "type": "response.output_item.added",
            "response_id": rid,
            "output_index": 0,
            "item": {"type": "message", "id": item, "role": "assistant"},
        },
    ]
    if text:
        events.append({"type": "response.text.delta", **base, "delta": text})
    if seconds:
        audio = base64.b64encode(pcm(seconds)).decode()
        events.append({"type": "response.audio.delta", **base, "delta": audio})
    for index, (call_id, name) in enumerate(calls or [], start=1):
        events.append(
            {
                "type": "response.function_call_arguments.done",
                "response_id": rid,
                "item_id": f"fc_{call_id}",
                "output_index": index,
                "call_id": call_id,
                "name": name,
                "arguments": '{"city": "Paris"}',
            },
        )
    if end:
        events += finish(rid, text, audio=bool(seconds))
    return events


def finish(
    rid: str,
    text: str,
    *,
    audio: bool = True,
    status: str = "completed",
) -> list[dict]:
    item = f"msg_{rid}"
    base = {
        "response_id": rid,
        "item_id": item,
        "output_index": 0,
        "content_index": 0,
    }
    events = [{"type": "response.text.done", **base, "text": text}]
    metadata = {}
    if audio:
        events.append({"type": "response.audio.done", **base})
        metadata["prism_drain_token"] = f"drn_{rid}"
    events.append(
        {
            "type": "response.done",
            "response": {"id": rid, "status": status, "metadata": metadata},
        },
    )
    return events


def caller(item: str, transcript: str) -> list[dict]:
    """The caller says one turn, from speech start to its final transcript."""
    return [
        {"type": "input_audio_buffer.speech_started", "item_id": item},
        {
            "type": "conversation.item.input_audio_transcription.delta",
            "item_id": item,
            "delta": transcript[:3],
            "transcript": transcript[:3],
        },
        {"type": "input_audio_buffer.speech_stopped", "item_id": item},
        {"type": "input_audio_buffer.committed", "item_id": item},
        {
            "type": "conversation.item.input_audio_transcription.completed",
            "item_id": item,
            "transcript": transcript,
        },
    ]
