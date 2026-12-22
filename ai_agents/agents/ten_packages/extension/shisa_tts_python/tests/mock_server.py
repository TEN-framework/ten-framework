#
# This file is part of TEN Framework, an open source project.
# Licensed under the Apache License, Version 2.0.
# See the LICENSE file for more information.
#
"""Local stand-in for Shisa's WebSocket TTS (``/ws/tts/realtime``)."""

import asyncio
import json
import threading
from dataclasses import dataclass, field

from websockets.asyncio.server import serve
from websockets.datastructures import Headers
from websockets.http11 import Response


@dataclass
class Speak:
    """Scripted reply to one ``tts.speak``."""

    chunks: list[bytes] = field(default_factory=lambda: [b"\x01\x02" * 480])
    error: str = ""  # tts.error code sent instead of audio
    # Send the router-owned shape: the real code nested under "error".
    nested_error: bool = False
    backend_failed: bool = False  # backend_request_failed + usage
    close_before_audio: bool = False
    close_after_audio: bool = False
    first_delay_s: float = 0.0
    chunk_delay_s: float = 0.0


class MockShisaTTSServer:
    def __init__(self) -> None:
        self.speaks: list[Speak] = []
        self.default = Speak()
        self.received: list[dict] = []
        self.headers: list[dict] = []
        self.sessions = 0
        self.session_error = ""  # tts.error code for session.update
        self.created_sample_rate: int | None = None
        self.reject_status = 0
        self.reject_code = "invalid_token"
        self.stall_handshake = False
        self.overlapping_speaks = 0
        self._loop = asyncio.new_event_loop()
        self._server = None
        self._ready = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)

    # -- server ------------------------------------------------------------
    def _run(self) -> None:
        asyncio.set_event_loop(self._loop)
        self._loop.run_until_complete(self._start())
        self._ready.set()
        self._loop.run_forever()

    async def _start(self) -> None:
        self._server = await serve(
            self._handler,
            "127.0.0.1",
            0,
            process_request=self._process_request,
            max_size=None,
        )

    def _process_request(self, _connection, request):
        self.headers.append(dict(request.headers))
        if self.reject_status:
            body = json.dumps(
                {"error": {"code": self.reject_code, "message": "Rejected"}}
            ).encode()
            return Response(
                self.reject_status,
                "Rejected",
                Headers([("Content-Length", str(len(body)))]),
                body,
            )
        return None

    async def _handler(self, websocket) -> None:
        self.sessions += 1
        busy = False
        rate = 24000
        try:
            async for message in websocket:
                event = json.loads(message)
                self.received.append(event)
                kind = event.get("type")
                if kind == "session.update":
                    if self.stall_handshake:
                        await asyncio.sleep(3600)
                    if self.session_error:
                        await websocket.send(
                            json.dumps(
                                {
                                    "type": "tts.error",
                                    "id": event.get("id"),
                                    "code": self.session_error,
                                    "message": "rejected",
                                }
                            )
                        )
                        continue
                    session = event["session"]
                    rate = (
                        self.created_sample_rate
                        or session.get("sample_rate")
                        or 24000
                    )
                    await websocket.send(
                        json.dumps(
                            {
                                "type": "session.created",
                                "session": {
                                    "id": "sess",
                                    "service": "shisa/tts",
                                    "voice_id": session.get("voice_id"),
                                    "format": session.get("format"),
                                    "sample_rate": rate,
                                    "model": "mock",
                                },
                            }
                        )
                    )
                elif kind == "tts.speak":
                    if busy:
                        self.overlapping_speaks += 1
                    busy = True
                    script = self.speaks.pop(0) if self.speaks else self.default
                    await self._speak(websocket, event, script, rate)
                    busy = False
        except Exception:  # pylint: disable=broad-exception-caught
            return

    async def _speak(self, websocket, event, script: Speak, rate: int) -> None:
        speak_id = event.get("id")
        if script.close_before_audio:
            await websocket.close(1011, "backend went away")
            return
        if script.error:
            event = {
                "type": "tts.error",
                "id": speak_id,
                "code": script.error,
                "message": f"{script.error} happened",
            }
            if script.nested_error:
                event["code"] = "error"
                event["error"] = {"code": script.error, "type": script.error}
            await websocket.send(json.dumps(event))
            return
        await websocket.send(
            json.dumps(
                {
                    "type": "tts.audio.start",
                    "id": speak_id,
                    "sample_rate": rate,
                }
            )
        )
        if script.first_delay_s:
            await asyncio.sleep(script.first_delay_s)
        for chunk in script.chunks:
            await websocket.send(chunk)
            if script.chunk_delay_s:
                await asyncio.sleep(script.chunk_delay_s)
        if script.close_after_audio:
            await websocket.close(1011, "backend went away")
            return
        if script.backend_failed:
            await websocket.send(
                json.dumps(
                    {
                        "type": "tts.error",
                        "id": speak_id,
                        "code": "backend_request_failed",
                        "message": "Backend TTS request failed",
                    }
                )
            )
        else:
            await websocket.send(
                json.dumps({"type": "tts.audio.done", "id": speak_id})
            )
        await websocket.send(
            json.dumps({"type": "tts.usage", "client_id": speak_id})
        )

    # -- helpers -------------------------------------------------------------
    @property
    def url(self) -> str:
        port = self._server.sockets[0].getsockname()[1]
        return f"ws://127.0.0.1:{port}/ws/tts/realtime"

    def speak_texts(self) -> list[str]:
        return [e["text"] for e in self.received if e["type"] == "tts.speak"]

    def __enter__(self) -> "MockShisaTTSServer":
        self._thread.start()
        self._ready.wait(5)
        return self

    def __exit__(self, *exc) -> None:
        async def shutdown():
            self._server.close()

        asyncio.run_coroutine_threadsafe(shutdown(), self._loop).result(5)
        self._loop.call_soon_threadsafe(self._loop.stop)
        self._thread.join(5)
