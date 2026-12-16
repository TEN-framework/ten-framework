#
# This file is part of TEN Framework, an open source project.
# Licensed under the Apache License, Version 2.0.
# See the LICENSE file for more information.
#
"""Client tests against a real local WebSocket server."""

import asyncio
import base64
import json
import time

import pytest
from websockets.asyncio.server import serve
from websockets.datastructures import Headers
from websockets.exceptions import ConnectionClosedOK, InvalidStatus
from websockets.http11 import Response

from ..websocket import MAX_AUDIO_CHUNK, SessionRejected, ShisaASRClient

UPDATE = {"type": "session.update", "session": {"language": "en"}}


class Server:
    def __init__(self, behaviour: str = "ok", reject_status: int = 401):
        self.behaviour = behaviour
        self.reject_status = reject_status
        self.received: list[dict] = []
        self.headers: dict = {}
        self.server = None
        self.closed = asyncio.Event()

    async def handler(self, websocket):
        self.headers = dict(websocket.request.headers)
        try:
            async for message in websocket:
                event = json.loads(message)
                self.received.append(event)
                if event["type"] == "session.update":
                    if self.behaviour == "ok":
                        await websocket.send(
                            json.dumps(
                                {
                                    "type": "session.created",
                                    "session_id": "asr_sess_1",
                                    "seq": 1,
                                }
                            )
                        )
                    elif self.behaviour == "reject_config":
                        await websocket.send(
                            json.dumps(
                                {
                                    "type": "error",
                                    "code": "invalid_config",
                                    "message": "bad hotwords",
                                    "fatal": True,
                                }
                            )
                        )
                        await websocket.close(1008, "invalid config")
                    elif self.behaviour == "stall":
                        while True:
                            await websocket.send(json.dumps({"type": "noise"}))
                            await asyncio.sleep(0.05)
                if event["type"] == "session.close":
                    await websocket.close()
        finally:
            self.closed.set()

    def process_request(self, connection, request):
        if self.behaviour == "http_reject":
            body = json.dumps(
                {"error": {"code": "invalid_token", "message": "Invalid token"}}
            ).encode()
            return Response(
                self.reject_status,
                "Rejected",
                Headers([("Content-Length", str(len(body)))]),
                body,
            )
        return None

    async def __aenter__(self):
        self.server = await serve(
            self.handler,
            "127.0.0.1",
            0,
            process_request=self.process_request,
        )
        return self

    async def __aexit__(self, *exc):
        self.server.close()
        await self.server.wait_closed()

    @property
    def url(self) -> str:
        port = self.server.sockets[0].getsockname()[1]
        return f"ws://127.0.0.1:{port}/ws/asr/realtime"


def make_client(url, messages=None, closes=None, timeout=2.0):
    async def on_message(event):
        if messages is not None:
            messages.append(event)

    async def on_close(code, reason, exc):
        if closes is not None:
            closes.append((code, reason, exc))

    return ShisaASRClient(
        url=url,
        api_key="shsk:key",
        session_update=UPDATE,
        on_message=on_message,
        on_close=on_close,
        handshake_timeout=timeout,
    )


def test_handshake_sends_auth_and_session_update_then_audio():
    async def run():
        async with Server() as server:
            client = make_client(server.url)
            created = await client.connect()
            assert created["session_id"] == "asr_sess_1"
            assert client.connected
            await client.send_audio(b"\x01\x02" * (MAX_AUDIO_CHUNK // 2 + 10))
            await asyncio.sleep(0.1)
            await client.close()
            await asyncio.wait_for(server.closed.wait(), 2)
            return server

    server = asyncio.run(run())
    assert server.headers["authorization"] == "Bearer shsk:key"
    kinds = [event["type"] for event in server.received]
    assert kinds == [
        "session.update",
        "input_audio.append",
        "input_audio.append",
        "session.close",
    ]
    audio = b"".join(
        base64.b64decode(e["audio"])
        for e in server.received
        if e["type"] == "input_audio.append"
    )
    assert len(audio) == MAX_AUDIO_CHUNK + 20
    assert all(
        len(json.dumps(e)) < 65536
        for e in server.received
        if e["type"] == "input_audio.append"
    )


@pytest.mark.parametrize("status", [401, 403])
def test_http_rejection_surfaces_the_status(status):
    async def run():
        async with Server("http_reject", status) as server:
            client = make_client(server.url)
            with pytest.raises(InvalidStatus) as info:
                await client.connect()
            return info.value

    error = asyncio.run(run())
    assert error.response.status_code == status
    assert b"invalid_token" in error.response.body


def test_config_rejection_before_session_created():
    async def run():
        async with Server("reject_config") as server:
            client = make_client(server.url)
            with pytest.raises(SessionRejected) as info:
                await client.connect()
            return info.value

    error = asyncio.run(run())
    assert error.code == "invalid_config"
    assert error.event["fatal"] is True


def test_stalled_handshake_with_progress_frames_hits_one_deadline():
    async def run():
        async with Server("stall") as server:
            client = make_client(server.url, timeout=0.5)
            start = time.monotonic()
            with pytest.raises(asyncio.TimeoutError):
                await client.connect()
            return time.monotonic() - start

    assert asyncio.run(run()) < 2.0


def test_close_aborts_a_stalled_handshake_promptly():
    async def run():
        async with Server("stall") as server:
            client = make_client(server.url, timeout=10)
            task = asyncio.create_task(client.connect())
            await asyncio.sleep(0.2)
            start = time.monotonic()
            await client.close(graceful=False)
            with pytest.raises(ConnectionError):
                await task
            return time.monotonic() - start

    assert asyncio.run(run()) < 1.0


def test_server_close_after_ready_reports_normal_close():
    async def run():
        closes = []
        async with Server() as server:
            client = make_client(server.url, closes=closes)
            await client.connect()
            # Ask the server to end the session from its side.
            await client.websocket.send(json.dumps({"type": "session.close"}))
            for _ in range(50):
                if closes:
                    break
                await asyncio.sleep(0.05)
        return closes, client

    closes, client = asyncio.run(run())
    assert len(closes) == 1
    assert isinstance(closes[0][2], ConnectionClosedOK)
    assert not client.connected


def test_send_after_close_raises():
    async def run():
        async with Server() as server:
            client = make_client(server.url)
            await client.connect()
            await client.close()
            with pytest.raises(ConnectionError):
                await client.send_audio(b"\x00\x00")

    asyncio.run(run())
