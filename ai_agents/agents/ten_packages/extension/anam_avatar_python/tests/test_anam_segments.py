#
# This file is part of TEN Framework, an open source project.
# Licensed under the Apache License, Version 2.0.
# See the LICENSE file for more information.
#
"""Speech frames reach Anam in order, each naming the utterance it belongs to.

Asserted on the frames a local stand-in for Anam received, because the claim
is about what Anam sees: voice_end after the last audio of its utterance,
never ahead of it, and one segment_id per utterance.
"""

import asyncio
import json
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import websockets
from ten_runtime import (
    AsyncExtensionTester,
    AsyncTenEnvTester,
    AudioFrame,
    Cmd,
    CmdResult,
    Data,
    StatusCode,
)


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


class _AnamSocket:
    """Records every frame Anam's websocket receives."""

    def __init__(self) -> None:
        self.port = _free_port()
        self.uri = f"ws://127.0.0.1:{self.port}"
        self.frames: list[dict] = []
        self._lock = threading.Lock()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._started = threading.Event()
        self._stop: asyncio.Event | None = None
        self._thread = threading.Thread(target=self._run, daemon=True)

    def start(self) -> None:
        self._thread.start()
        assert self._started.wait(5), "stand-in websocket did not start"

    def stop(self) -> None:
        if self._loop is not None and self._stop is not None:
            self._loop.call_soon_threadsafe(self._stop.set)
        self._thread.join(timeout=5)

    def commands(self) -> list[str]:
        with self._lock:
            return [
                f["command"] for f in self.frames if f["command"] != "heartbeat"
            ]

    def speech(self) -> list[dict]:
        with self._lock:
            return [
                f
                for f in self.frames
                if f["command"] in ("voice", "voice_end", "voice_interrupt")
            ]

    async def _handler(self, websocket) -> None:
        async for message in websocket:
            with self._lock:
                self.frames.append(json.loads(message))

    def _run(self) -> None:
        loop = asyncio.new_event_loop()
        self._loop = loop
        asyncio.set_event_loop(loop)

        async def serve() -> None:
            self._stop = asyncio.Event()
            async with websockets.serve(self._handler, "127.0.0.1", self.port):
                self._started.set()
                await self._stop.wait()

        loop.run_until_complete(serve())
        loop.close()


class _AnamApi:
    """Answers the two session requests with a token and the socket address."""

    def __init__(self, websocket_address: str) -> None:
        self.port = _free_port()
        self.base_url = f"http://127.0.0.1:{self.port}"
        api = self
        self.websocket_address = websocket_address

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format, *args) -> None:  # noqa: A002
                return

            def do_POST(self) -> None:
                length = int(self.headers.get("content-length", 0))
                self.rfile.read(length)
                if self.path.endswith("/auth/session-token"):
                    body = {"sessionToken": "session-token"}
                elif self.path.endswith("/engine/session"):
                    body = {
                        "sessionId": "anam-session",
                        "websocketAddress": api.websocket_address,
                    }
                else:
                    body = {}
                reply = json.dumps(body).encode()
                self.send_response(200)
                self.send_header("content-type", "application/json")
                self.send_header("content-length", str(len(reply)))
                self.end_headers()
                self.wfile.write(reply)

        self._httpd = ThreadingHTTPServer(("127.0.0.1", self.port), Handler)
        self._thread = threading.Thread(
            target=self._httpd.serve_forever,
            kwargs={"poll_interval": 0.01},
            daemon=True,
        )

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()


def _audio(duration_ms: int = 40) -> AudioFrame:
    data = b"\x01\x00" * (24000 * duration_ms // 1000)
    frame = AudioFrame.create("pcm_frame")
    frame.set_bytes_per_sample(2)
    frame.set_sample_rate(24000)
    frame.set_number_of_channels(1)
    frame.set_samples_per_channel(len(data) // 2)
    frame.alloc_buf(len(data))
    buf = frame.lock_buf()
    buf[:] = data
    frame.unlock_buf(buf)
    return frame


def _tts_audio_end() -> Data:
    data = Data.create("tts_audio_end")
    data.set_property_from_json(
        None, json.dumps({"request_id": "r1", "reason": 1})
    )
    return data


def _wait(predicate, timeout: float = 10.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    return False


class _Tester(AsyncExtensionTester):
    def __init__(self, scenario, anam: _AnamSocket) -> None:
        super().__init__()
        self._scenario = scenario
        self._anam = anam
        self.failure: Exception | None = None

    async def on_start(self, ten_env: AsyncTenEnvTester) -> None:
        asyncio.create_task(self._run(ten_env))

    async def _run(self, ten_env: AsyncTenEnvTester) -> None:
        try:
            ready = await asyncio.to_thread(
                _wait, lambda: "init" in self._anam.commands()
            )
            assert ready, "the extension never connected to Anam"
            await self._scenario(ten_env, self._anam)
        except Exception as exc:  # pylint: disable=broad-exception-caught
            self.failure = exc
        finally:
            ten_env.stop_test()

    async def on_cmd(self, ten_env: AsyncTenEnvTester, cmd: Cmd) -> None:
        await ten_env.return_result(CmdResult.create(StatusCode.OK, cmd))


def _run(scenario) -> list[dict]:
    anam = _AnamSocket()
    anam.start()
    api = _AnamApi(anam.uri)
    api.start()
    try:
        tester = _Tester(scenario, anam)
        tester.set_test_mode_single(
            "anam_avatar_python",
            json.dumps(
                {
                    "agora_appid": "test-app",
                    "agora_appcert": "",
                    "channel": "test-channel",
                    "agora_video_uid": 4242,
                    "anam_api_key": "test-key",
                    "anam_base_url": api.base_url,
                    "anam_avatar_id": "test-avatar",
                    "input_audio_sample_rate": 24000,
                }
            ),
        )
        tester.run()
        if tester.failure is not None:
            raise tester.failure
        return anam.speech()
    finally:
        api.stop()
        anam.stop()


async def _until(anam: _AnamSocket, predicate) -> None:
    arrived = await asyncio.to_thread(_wait, lambda: predicate(anam.speech()))
    assert arrived, f"Anam stopped at {anam.commands()}"


def _ends(frames: list[dict]) -> int:
    return sum(1 for f in frames if f["command"] == "voice_end")


def test_voice_end_waits_for_the_audio_queued_ahead_of_it():
    """TTS reports the end while its audio is still queued; voice_end waits.

    Sent at once, voice_end would reach Anam before the last frames of the
    utterance it closes.
    """

    async def burst(ten_env, anam):
        for _ in range(5):
            await ten_env.send_audio_frame(_audio())
        await ten_env.send_data(_tts_audio_end())
        await _until(anam, lambda frames: _ends(frames) == 1)

    frames = _run(burst)

    assert [f["command"] for f in frames] == ["voice"] * 5 + ["voice_end"]
    ids = {f.get("segment_id") for f in frames}
    assert None not in ids, "a speech frame went out without a segment_id"
    assert len(ids) == 1, f"one utterance should be one segment: {ids}"


def test_each_utterance_is_its_own_segment():
    async def two(ten_env, anam):
        for expected in (1, 2):
            await ten_env.send_audio_frame(_audio())
            await ten_env.send_data(_tts_audio_end())
            await _until(anam, lambda frames, n=expected: _ends(frames) == n)

    frames = _run(two)

    assert [f["command"] for f in frames] == [
        "voice",
        "voice_end",
        "voice",
        "voice_end",
    ]
    assert frames[0]["segment_id"] == frames[1]["segment_id"]
    assert frames[2]["segment_id"] == frames[3]["segment_id"]
    assert frames[0]["segment_id"] != frames[2]["segment_id"]


def test_an_interrupt_ends_the_cancelled_segment_then_interrupts():
    """voice_end naming the cancelled utterance, then voice_interrupt.

    What follows the interrupt is a new segment, not more of the old one.
    """

    async def interrupted(ten_env, anam):
        await ten_env.send_audio_frame(_audio())
        await _until(anam, lambda frames: len(frames) == 1)
        await ten_env.send_cmd(Cmd.create("flush"))
        await _until(anam, lambda frames: len(frames) == 3)
        await ten_env.send_audio_frame(_audio())
        await ten_env.send_data(_tts_audio_end())
        await _until(anam, lambda frames: _ends(frames) == 2)

    frames = _run(interrupted)

    assert [f["command"] for f in frames] == [
        "voice",
        "voice_end",
        "voice_interrupt",
        "voice",
        "voice_end",
    ]
    cancelled = frames[0]["segment_id"]
    assert frames[1]["segment_id"] == cancelled
    assert frames[3]["segment_id"] == frames[4]["segment_id"]
    assert frames[3]["segment_id"] != cancelled
