import asyncio
import json
import os
from pathlib import Path
import time
from types import SimpleNamespace
from unittest.mock import patch
import wave

import aiohttp
import pytest
from ten_runtime import (
    AsyncExtensionTester,
    AsyncTenEnvTester,
    AudioFrame,
    Data,
    TenError,
    TenErrorCode,
)
from typing_extensions import override

from yating_asr_python.client import YatingASRClient

SESSION_ID = "taiwanese-runtime-session"
FINALIZE_ID = "taiwanese-runtime-finalize"
FINAL_TEXT = "南投縣有二十七本鄉土教材"
LOCAL_TAIWANESE_WAV = Path(
    os.environ.get(
        "YATING_ASR_TEST_AUDIO_FILE",
        Path(__file__).parent / "fixtures" / "local" / "16k_zh_tw_news.wav",
    )
)


def _test_property(*, auto_connect: bool) -> dict:
    return {
        "auto_connect": auto_connect,
        "url": "wss://asr.api.yating.tw/ws/v1/",
        "params": {
            "api_key": "offline-standalone-key",
            "token_url": "https://asr.api.yating.tw/v1/token",
            "pipeline": "asr-zh-tw-std",
            "language": "zh-TW",
            "chunk_size_bytes": 2000,
            "finalize_mode": "empty_frame_then_reconnect",
            "connect_timeout_ms": 1000,
            "finalize_timeout_ms": 1000,
            "max_reconnect_attempts": 1,
        },
    }


def _failure(message: str) -> TenError:
    return TenError.create(
        error_code=TenErrorCode.ErrorCodeGeneric,
        error_message=message,
    )


class RuntimeLoadTester(AsyncExtensionTester):
    """Prove that the real addon can complete the TEN lifecycle."""

    def __init__(self) -> None:
        super().__init__()
        self.stop_task: asyncio.Task[None] | None = None

    async def _stop_after_lifecycle(self, ten_env: AsyncTenEnvTester) -> None:
        await asyncio.sleep(0.1)
        ten_env.stop_test()

    @override
    async def on_start(self, ten_env: AsyncTenEnvTester) -> None:
        self.stop_task = asyncio.create_task(
            self._stop_after_lifecycle(ten_env)
        )

    @override
    async def on_data(self, ten_env: AsyncTenEnvTester, data: Data) -> None:
        if data.get_name() == "error":
            payload, _ = data.get_property_to_json(None)
            ten_env.stop_test(
                _failure(f"unexpected extension error: {payload}")
            )

    @override
    async def on_stop(self, _ten_env: AsyncTenEnvTester) -> None:
        if self.stop_task is not None:
            self.stop_task.cancel()
            await asyncio.gather(self.stop_task, return_exceptions=True)


class _CaptureResponse:
    status = 201

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        return None

    async def json(self, **_kwargs):
        return {"success": True, "auth_token": "offline-one-time-token"}


class _CaptureWebSocket:
    def __init__(self) -> None:
        self.closed = False
        self.close_code = None
        self.sent: list[bytes] = []
        self.events: asyncio.Queue[dict] = asyncio.Queue()
        self.events.put_nowait({"status": "ok"})

    async def receive(self):
        event = await self.events.get()
        return SimpleNamespace(
            type=aiohttp.WSMsgType.TEXT,
            data=json.dumps(event),
        )

    async def send_bytes(self, payload: bytes) -> None:
        self.sent.append(payload)
        if payload == b"":
            await self.events.put(
                {
                    "pipe": {
                        "asr_state": "utterance_end",
                        "asr_sentence": FINAL_TEXT,
                        "asr_final": True,
                        "asr_begin_time": 0.0,
                        "asr_end_time": 0.07,
                        "asr_eof": True,
                    }
                }
            )

    async def close(self) -> None:
        self.closed = True

    def exception(self):
        return None


class _CaptureSession:
    def __init__(self) -> None:
        self.posts: list[tuple[str, dict]] = []
        self.websockets: list[tuple[str, dict, _CaptureWebSocket]] = []

    def post(self, url: str, **kwargs):
        self.posts.append((url, kwargs))
        return _CaptureResponse()

    async def ws_connect(self, url: str, **kwargs):
        websocket = _CaptureWebSocket()
        self.websockets.append((url, kwargs, websocket))
        return websocket


class CaptureYatingTransport:
    """Run the real Yating client against an in-memory transport."""

    sessions: list[_CaptureSession] = []

    @classmethod
    def create_client(cls, config):
        session = _CaptureSession()
        cls.sessions.append(session)
        return YatingASRClient(config, session=session)


class _SilentEofWebSocket(_CaptureWebSocket):
    async def send_bytes(self, payload: bytes) -> None:
        self.sent.append(payload)
        if payload == b"":
            await self.events.put(
                {
                    "pipe": {
                        "asr_state": "utterance_end",
                        "asr_eof": True,
                    }
                }
            )


class _SilentEofSession(_CaptureSession):
    async def ws_connect(self, url: str, **kwargs):
        websocket = _SilentEofWebSocket()
        self.websockets.append((url, kwargs, websocket))
        return websocket


class SilentEofYatingTransport:
    """Return a confirmed EOF without a transcript for silent PCM."""

    sessions: list[_CaptureSession] = []

    @classmethod
    def create_client(cls, config):
        session = _SilentEofSession()
        cls.sessions.append(session)
        return YatingASRClient(config, session=session)


class RuntimeAudioFinalizeTester(AsyncExtensionTester):
    """Drive audio/finalize through the real TEN routing path."""

    def __init__(
        self,
        audio_payloads: list[bytes] | None = None,
        frame_interval_seconds: float = 0.01,
        expect_final: bool = True,
    ) -> None:
        super().__init__()
        self.audio_payloads = audio_payloads or [b"\x01\x02" * 160] * 7
        self.frame_interval_seconds = frame_interval_seconds
        self.expect_final = expect_final
        self.sender_task: asyncio.Task[None] | None = None
        self.watchdog_task: asyncio.Task[None] | None = None
        self.received_names: list[str] = []
        self.final_received = False
        self.finalize_end_received = False

    @staticmethod
    def _audio_frame(payload: bytes) -> AudioFrame:
        frame = AudioFrame.create("pcm_frame")
        frame.set_property_from_json(
            "metadata", json.dumps({"session_id": SESSION_ID})
        )
        frame.alloc_buf(len(payload))
        buffer = frame.lock_buf()
        buffer[:] = payload
        frame.unlock_buf(buffer)
        return frame

    async def _send_audio_and_finalize(
        self, ten_env: AsyncTenEnvTester
    ) -> None:
        for payload in self.audio_payloads:
            error = await ten_env.send_audio_frame(self._audio_frame(payload))
            if error is not None:
                ten_env.stop_test(_failure("failed to send test audio frame"))
                return
            await asyncio.sleep(self.frame_interval_seconds)

        finalize = Data.create("asr_finalize")
        finalize.set_property_from_json(
            None,
            json.dumps(
                {
                    "finalize_id": FINALIZE_ID,
                    "metadata": {"session_id": SESSION_ID},
                }
            ),
        )
        error = await ten_env.send_data(finalize)
        if error is not None:
            ten_env.stop_test(_failure("failed to send asr_finalize"))

    async def _watchdog(self, ten_env: AsyncTenEnvTester) -> None:
        await asyncio.sleep(5)
        ten_env.stop_test(
            _failure("TEN standalone audio/finalize test exceeded 5 seconds")
        )

    @override
    async def on_start(self, ten_env: AsyncTenEnvTester) -> None:
        self.sender_task = asyncio.create_task(
            self._send_audio_and_finalize(ten_env)
        )
        self.watchdog_task = asyncio.create_task(self._watchdog(ten_env))

    @override
    async def on_data(self, ten_env: AsyncTenEnvTester, data: Data) -> None:
        name = data.get_name()
        if name not in {"asr_result", "asr_finalize_end", "error"}:
            return
        self.received_names.append(name)
        payload_json, _ = data.get_property_to_json(None)
        payload = json.loads(payload_json)

        if name == "error":
            ten_env.stop_test(
                _failure(f"unexpected extension error: {payload}")
            )
            return
        if name == "asr_result" and payload.get("final") is True:
            if not self.expect_final:
                ten_env.stop_test(
                    _failure("silent audio produced an unexpected ASR result")
                )
                return
            if payload.get("text") != FINAL_TEXT:
                ten_env.stop_test(_failure("unexpected Taiwanese transcript"))
                return
            if payload.get("language") != "zh-TW":
                ten_env.stop_test(_failure("ASR language is not zh-TW"))
                return
            metadata = payload.get("metadata") or {}
            if metadata.get("session_id") != SESSION_ID:
                ten_env.stop_test(_failure("ASR session_id was not preserved"))
                return
            asr_info = metadata.get("asr_info") or {}
            if asr_info.get("pipeline") != "asr-zh-tw-std":
                ten_env.stop_test(
                    _failure("ASR pipeline metadata is not Taiwanese")
                )
                return
            self.final_received = True

        if name == "asr_finalize_end":
            metadata = payload.get("metadata") or {}
            if payload.get("finalize_id") != FINALIZE_ID:
                ten_env.stop_test(_failure("finalize_id was not preserved"))
                return
            if metadata.get("session_id") != SESSION_ID:
                ten_env.stop_test(
                    _failure("finalize session_id was not preserved")
                )
                return
            self.finalize_end_received = True

        if self.finalize_end_received and (
            self.final_received or not self.expect_final
        ):
            ten_env.stop_test()

    @override
    async def on_stop(self, _ten_env: AsyncTenEnvTester) -> None:
        for task in (self.sender_task, self.watchdog_task):
            if task is not None:
                task.cancel()
        await asyncio.gather(
            *(
                task
                for task in (self.sender_task, self.watchdog_task)
                if task is not None
            ),
            return_exceptions=True,
        )


def test_ten_runtime_loads_yating_addon_without_network(
    ten_runtime_app, monkeypatch
):
    del ten_runtime_app
    monkeypatch.delenv("YATING_ASR_API_KEY", raising=False)
    monkeypatch.setenv("YATING_ASR_TEST_MODE", "offline")
    tester = RuntimeLoadTester()
    tester.set_test_mode_single(
        "yating_asr_python",
        json.dumps(_test_property(auto_connect=False)),
    )

    error = tester.run()

    assert error is None, error.error_message() if error else ""


def test_ten_runtime_routes_taiwanese_audio_result_and_finalize(
    ten_runtime_app, monkeypatch
):
    del ten_runtime_app
    monkeypatch.delenv("YATING_ASR_API_KEY", raising=False)
    monkeypatch.setenv("YATING_ASR_TEST_MODE", "offline")
    CaptureYatingTransport.sessions.clear()
    tester = RuntimeAudioFinalizeTester()
    tester.set_test_mode_single(
        "yating_asr_python",
        json.dumps(_test_property(auto_connect=True)),
    )

    with patch(
        "yating_asr_python.extension.YatingASRClient",
        CaptureYatingTransport.create_client,
    ):
        error = tester.run()

    assert error is None, error.error_message() if error else ""
    assert tester.received_names.index(
        "asr_result"
    ) < tester.received_names.index("asr_finalize_end")
    first_session = CaptureYatingTransport.sessions[0]
    assert (
        first_session.posts[0][1]["headers"]["key"] == "offline-standalone-key"
    )
    assert first_session.posts[0][1]["json"] == {"pipeline": "asr-zh-tw-std"}
    assert first_session.websockets[0][1]["params"] == {
        "token": "offline-one-time-token"
    }
    first_websocket = first_session.websockets[0][2]
    assert [len(payload) for payload in first_websocket.sent] == [2000, 240, 0]


def test_ten_runtime_silent_audio_completes_on_confirmed_eof(
    ten_runtime_app, monkeypatch
):
    del ten_runtime_app
    monkeypatch.delenv("YATING_ASR_API_KEY", raising=False)
    monkeypatch.setenv("YATING_ASR_TEST_MODE", "offline")
    SilentEofYatingTransport.sessions.clear()
    tester = RuntimeAudioFinalizeTester(
        audio_payloads=[bytes(320)] * 7,
        expect_final=False,
    )
    tester.set_test_mode_single(
        "yating_asr_python",
        json.dumps(_test_property(auto_connect=True)),
    )

    with patch(
        "yating_asr_python.extension.YatingASRClient",
        SilentEofYatingTransport.create_client,
    ):
        error = tester.run()

    assert error is None, error.error_message() if error else ""
    assert tester.finalize_end_received
    assert not tester.final_received
    first_websocket = SilentEofYatingTransport.sessions[0].websockets[0][2]
    assert [len(payload) for payload in first_websocket.sent] == [2000, 240, 0]


@pytest.mark.skipif(
    not LOCAL_TAIWANESE_WAV.exists(),
    reason="local Taiwanese news WAV is not installed",
)
def test_ten_runtime_streams_local_taiwanese_wav_at_live_cadence(
    ten_runtime_app, monkeypatch
):
    del ten_runtime_app
    monkeypatch.delenv("YATING_ASR_API_KEY", raising=False)
    monkeypatch.setenv("YATING_ASR_TEST_MODE", "offline")

    frame_count = 101
    samples_per_frame = 320  # 20 ms at 16 kHz.
    with wave.open(str(LOCAL_TAIWANESE_WAV), "rb") as wav_file:
        assert wav_file.getframerate() == 16_000
        assert wav_file.getnchannels() == 1
        assert wav_file.getsampwidth() == 2
        wav_file.setpos(16_000)  # Skip the initial silence.
        pcm = wav_file.readframes(frame_count * samples_per_frame)

    frame_bytes = samples_per_frame * 2
    audio_payloads = [
        pcm[offset : offset + frame_bytes]
        for offset in range(0, len(pcm), frame_bytes)
    ]
    assert len(audio_payloads) == frame_count
    assert all(len(payload) == frame_bytes for payload in audio_payloads)

    CaptureYatingTransport.sessions.clear()
    tester = RuntimeAudioFinalizeTester(
        audio_payloads=audio_payloads,
        frame_interval_seconds=0.02,
    )
    tester.set_test_mode_single(
        "yating_asr_python",
        json.dumps(_test_property(auto_connect=True)),
    )

    started = time.monotonic()
    with patch(
        "yating_asr_python.extension.YatingASRClient",
        CaptureYatingTransport.create_client,
    ):
        error = tester.run()
    elapsed = time.monotonic() - started

    assert error is None, error.error_message() if error else ""
    assert elapsed >= 1.9
    first_websocket = CaptureYatingTransport.sessions[0].websockets[0][2]
    sent_audio = b"".join(first_websocket.sent[:-1])
    assert first_websocket.sent[-1] == b""
    assert sent_audio == pcm
    assert [len(payload) for payload in first_websocket.sent] == [
        *([2000] * 32),
        640,
        0,
    ]
