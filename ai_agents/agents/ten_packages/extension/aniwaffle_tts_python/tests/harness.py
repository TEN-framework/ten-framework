"""A local Aniwaffle server and a TEN environment that records events.

The real extension, the real TTS base class and real WebSockets run in the
tests; only the vendor and the TEN message transport are replaced.
"""

import asyncio
import base64
import json
from http import HTTPStatus
from typing import Any

import websockets
from ten_runtime import Data

from aniwaffle_tts_python.extension import AniwaffleTTSExtension

API_KEY = "awp_test_0123456789abcdefghij"
FATAL, NON_FATAL = -1000, 1000
REQUEST_END, INTERRUPTED, ERROR = 1, 2, 3


async def until(condition: Any) -> None:
    """Wait for something that sets no event, but not for ever."""

    async def poll() -> None:
        while not condition():
            await asyncio.sleep(0.01)

    await asyncio.wait_for(poll(), 5)


def pcm_for(text: str) -> bytes:
    """Distinct, playable PCM for a text: 10 ms at 24 kHz per character."""
    sample = (sum(text.encode()) % 100 + 1).to_bytes(2, "little")
    return sample * 240 * len(text)


def audio_event(pcm: bytes, rate: int = 24000, **extra: Any) -> dict:
    audio = base64.b64encode(pcm).decode()
    return {
        "event": "audio",
        "format": f"pcm_{rate}",
        "audio": audio,
        **extra,
    }


class Connection:
    def __init__(self, socket: Any) -> None:
        self.socket = socket
        self.headers = socket.request.headers
        self.events: list[dict] = []
        self.closed = asyncio.Event()

    @property
    def texts(self) -> list[str]:
        return [e["text"] for e in self.events if e["event"] == "text"]

    async def send(self, *events: dict) -> None:
        for event in events:
            await self.socket.send(json.dumps({"request_id": "rq_1", **event}))

    async def receive(self) -> dict:
        event = json.loads(await self.socket.recv())
        self.events.append(event)
        return event

    async def receive_until(self, name: str) -> None:
        while (await self.receive())["event"] != name:
            pass


async def speak(connection: Connection) -> None:
    """The default vendor behavior: one audio event for each flush."""
    rate, pending = 24000, ""
    while True:
        event = await connection.receive()
        if event["event"] == "start":
            rate = int(event["request"]["output_format"][4:])
        elif event["event"] == "text":
            pending += event["text"]
        else:
            if pending:
                await connection.send(audio_event(pcm_for(pending), rate))
            pending = ""
            if event["event"] == "stop":
                await connection.send(
                    {"event": "usage", "usage": {}},
                    {"event": "finish", "reason": "stop"},
                )
                return


def failing(
    code: str, *, after: bytes = b"", retryable: bool = False, **extra: Any
) -> Any:
    """A script that ends with an error event, `after` some audio."""

    async def script(connection: Connection) -> None:
        await connection.receive_until("flush")
        if after:
            await connection.send(audio_event(after))
        await connection.send(
            {"event": "error", "code": code, "retryable": retryable, **extra}
        )

    return script


def refusal(status: int, code: str = "", **headers: str) -> Any:
    """A refused handshake, with the API's JSON body if there is a code."""
    event = {
        "event": "error",
        "request_id": "rq_0",
        "code": code,
        "retryable": status >= 500,
        "detail": f"Refused {API_KEY}\n because of {code}.",
    }
    body = json.dumps(event) if code else "<html>secret page</html>"
    return status, headers, body


class FakeAniwaffle:
    """Runs `scripts` for the first requests, then `speak` for the rest.

    `refusals` answer the first handshakes.
    """

    def __init__(self, *scripts: Any, refusals: Any = ()) -> None:
        self.scripts = list(scripts)
        self.refusals = list(refusals)
        self.connections: list[Connection] = []
        self.handshakes = 0

    async def __aenter__(self) -> "FakeAniwaffle":
        self.server = await websockets.serve(
            self._handle, "127.0.0.1", 0, process_request=self._handshake
        )
        self.port = self.server.sockets[0].getsockname()[1]
        self.url = f"ws://127.0.0.1:{self.port}/v1/tts/stream"
        return self

    async def __aexit__(self, *_: Any) -> None:
        self.server.close()
        await self.server.wait_closed()

    def _handshake(self, connection: Any, _request: Any) -> Any:
        self.handshakes += 1
        if not self.refusals:
            return None
        status, headers, body = self.refusals.pop(0)
        response = connection.respond(HTTPStatus(status), body)
        for name, value in headers.items():
            response.headers[name.replace("_", "-")] = value
        return response

    async def _handle(self, socket: Any) -> None:
        connection = Connection(socket)
        self.connections.append(connection)
        script = self.scripts.pop(0) if self.scripts else speak
        try:
            await script(connection)
        except websockets.ConnectionClosed:
            pass
        finally:
            await socket.close()
            connection.closed.set()


class RecordingTenEnv:
    def __init__(self, properties: dict) -> None:
        self.properties = properties
        self.events: list[tuple[str, Any]] = []
        self.logs: list[str] = []
        # Set to make TEN stop taking audio, or refuse it.
        self.audio_gate: asyncio.Event | None = None
        # Called with each sent event, before TEN's send returns.
        self.after_send: Any = None
        self._changed = asyncio.Event()

    def __getattr__(self, name: str) -> Any:
        if name.startswith("log_"):
            return lambda message, *_, **__: self.logs.append(str(message))
        raise AttributeError(name)

    async def get_property_to_json(self, _path: str) -> tuple[str, None]:
        return json.dumps(self.properties), None

    async def send_cmd(self, *_: Any, **__: Any) -> tuple[None, None]:
        return None, None

    async def send_data(self, data: Any, *_: Any) -> None:
        payload, _error = data.get_property_to_json("")
        event = json.loads(payload)
        self._add(data.get_name(), event)
        if self.after_send is not None:
            await self.after_send(data.get_name(), event)

    async def send_audio_frame(self, frame: Any, *_: Any) -> None:
        if self.audio_gate is not None:
            await self.audio_gate.wait()
        self._add(
            "pcm_frame",
            {
                "pcm": bytes(frame.get_buf()),
                "rate": frame.get_sample_rate(),
                "channels": frame.get_number_of_channels(),
                "width": frame.get_bytes_per_sample(),
            },
        )

    def _add(self, name: str, payload: Any) -> None:
        self.events.append((name, payload))
        self._changed.set()

    def named(self, name: str) -> list[Any]:
        return [payload for event, payload in self.events if event == name]

    async def wait_for(self, name: str, count: int = 1) -> list[Any]:
        async def wait() -> list[Any]:
            while len(self.named(name)) < count:
                self._changed.clear()
                await self._changed.wait()
            return self.named(name)

        return await asyncio.wait_for(wait(), timeout=10)


class Harness:
    """`async with Harness(server) as tts:` starts and stops an extension."""

    def __init__(self, server: Any = None, **properties: Any) -> None:
        params = {"api_key": API_KEY, **properties.pop("params", {})}
        if server is not None:
            params.setdefault("url", server.url)
        self.env = RecordingTenEnv({"params": params, **properties})
        self.extension = AniwaffleTTSExtension("tts")

    async def __aenter__(self) -> "Harness":
        await self.extension.on_init(self.env)
        await self.extension.on_start(self.env)
        return self

    async def __aexit__(self, *_: Any) -> None:
        await self.extension.on_stop(self.env)

    async def _data(self, name: str, payload: dict) -> None:
        data = Data.create(name)
        data.set_property_from_json(None, json.dumps(payload))
        await self.extension.on_data(self.env, data)

    async def say(self, text: str, request_id: str = "r1", end: bool = True):
        await self._data(
            "tts_text_input",
            {
                "request_id": request_id,
                "text": text,
                "text_input_end": end,
                "metadata": {"session_id": "s", "turn_id": request_id},
            },
        )

    async def flush(self) -> None:
        await self._data("tts_flush", {"flush_id": "f", "metadata": {}})

    async def ended(self, count: int = 1) -> list[dict]:
        return await self.env.wait_for("tts_audio_end", count)

    def everything(self) -> str:
        """All events and logs, to search for what must not be there."""
        return json.dumps(self.env.events, default=repr) + str(self.env.logs)

    def pcm(self) -> bytes:
        return b"".join(f["pcm"] for f in self.env.named("pcm_frame"))

    def order(self) -> list[str]:
        """Request events in order, with repeated audio frames collapsed."""
        names: list[str] = []
        for name, payload in self.env.events:
            if name in ("tts_audio_start", "tts_audio_end"):
                name = f"{name}:{payload['request_id']}"
            elif name not in ("pcm_frame", "error", "tts_flush_end"):
                continue
            if name != "pcm_frame" or names[-1:] != ["pcm_frame"]:
                names.append(name)
        return names

    def metrics(self, name: str) -> list[Any]:
        metrics = [m["metrics"] for m in self.env.named("metrics")]
        return [m[name] for m in metrics if name in m]
