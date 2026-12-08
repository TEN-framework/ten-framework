"""Live validation of auto-detect asr_result.language against real vendor audio.

Opt in with:

  export XFYUN_ASR_DIALECT_LIVE_TEST=1
  export XFYUN_ASR_LIVE_APP_ID=...
  export XFYUN_ASR_LIVE_ACCESS_KEY_ID=...
  export XFYUN_ASR_LIVE_ACCESS_KEY_SECRET=...
  export XFYUN_ASR_LIVE_HOST=api-sgp.iflyaisol.com   # optional
  export XFYUN_ASR_LIVE_AUDIO_DIR=/app/code/agora_rtc/tests/acg_data  # optional

Run from the extension root after `tman install` / tests build:

  tests/bin/start -s tests/test_live_auto_detect.py
"""

from __future__ import annotations

import asyncio
import json
import os
import time
from pathlib import Path
from typing import Any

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

LIVE_TEST_ENV = "XFYUN_ASR_DIALECT_LIVE_TEST"
DEFAULT_AUDIO_DIR = Path("/app/code/agora_rtc/tests/acg_data")
SAMPLE_RATE = 16_000
BYTES_PER_SAMPLE = 2
BYTES_PER_SECOND = SAMPLE_RATE * BYTES_PER_SAMPLE
FRAME_BYTES = 640
SESSION_ID = "xfyun-live-auto"
FINALIZE_ID = "xfyun-live-finalize"


def _failure(message: str) -> TenError:
    return TenError.create(
        error_code=TenErrorCode.ErrorCodeGeneric,
        error_message=message,
    )


def _load_pcm(audio_file: Path) -> bytes:
    pcm = audio_file.read_bytes()
    if not pcm or len(pcm) % BYTES_PER_SAMPLE:
        raise ValueError(f"invalid PCM16 file: {audio_file}")
    return pcm


def _require_env(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        pytest.fail(f"{name} is required when {LIVE_TEST_ENV}=1")
    return value


def _live_property() -> dict[str, Any]:
    return {
        "auto_connect": True,
        "params": {
            "app_id": _require_env("XFYUN_ASR_LIVE_APP_ID"),
            "access_key_id": _require_env("XFYUN_ASR_LIVE_ACCESS_KEY_ID"),
            "access_key_secret": _require_env(
                "XFYUN_ASR_LIVE_ACCESS_KEY_SECRET"
            ),
            "host": os.environ.get(
                "XFYUN_ASR_LIVE_HOST", "api-sgp.iflyaisol.com"
            ),
            "lang": "autominor_pgs",
            "recognized_language": "",
        },
    }


class LiveAutoDetectTester(AsyncExtensionTester):
    def __init__(self, pcm: bytes, expected_language: str, label: str) -> None:
        super().__init__()
        self.pcm = pcm
        self.expected_language = expected_language
        self.label = label
        self.connected = asyncio.Event()
        self.final_results: list[dict[str, Any]] = []
        self.sender_task: asyncio.Task[None] | None = None
        self.watchdog_task: asyncio.Task[None] | None = None

    @staticmethod
    def _audio_frame(payload: bytes) -> AudioFrame:
        frame = AudioFrame.create("pcm_frame")
        frame.set_property_from_json(
            "metadata",
            json.dumps({"session_id": SESSION_ID}),
        )
        frame.alloc_buf(len(payload))
        buffer = frame.lock_buf()
        buffer[:] = payload
        frame.unlock_buf(buffer)
        return frame

    async def _stream_and_finalize(self, ten_env: AsyncTenEnvTester) -> None:
        try:
            await asyncio.wait_for(self.connected.wait(), timeout=30)
        except asyncio.TimeoutError:
            ten_env.stop_test(
                _failure(f"{self.label}: extension did not reach connected")
            )
            return

        started = time.monotonic()
        sent_bytes = 0
        for offset in range(0, len(self.pcm), FRAME_BYTES):
            payload = self.pcm[offset : offset + FRAME_BYTES]
            error = await ten_env.send_audio_frame(self._audio_frame(payload))
            if error is not None:
                ten_env.stop_test(_failure(f"{self.label}: audio frame failed"))
                return
            sent_bytes += len(payload)
            target = started + sent_bytes / BYTES_PER_SECOND
            await asyncio.sleep(max(0, target - time.monotonic()))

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
        if await ten_env.send_data(finalize) is not None:
            ten_env.stop_test(_failure(f"{self.label}: asr_finalize failed"))

    async def _watchdog(self, ten_env: AsyncTenEnvTester) -> None:
        await asyncio.sleep(len(self.pcm) / BYTES_PER_SECOND + 90)
        ten_env.stop_test(_failure(f"{self.label}: watchdog timeout"))

    @override
    async def on_start(self, ten_env: AsyncTenEnvTester) -> None:
        self.sender_task = asyncio.create_task(
            self._stream_and_finalize(ten_env)
        )
        self.watchdog_task = asyncio.create_task(self._watchdog(ten_env))

    def _finish_success(self, ten_env: AsyncTenEnvTester) -> None:
        print(
            json.dumps(
                {
                    "vendor": "xfyun_dialect",
                    "label": self.label,
                    "expected_language": self.expected_language,
                    "final_results": self.final_results,
                },
                ensure_ascii=False,
            )
        )
        nonempty = [
            item
            for item in self.final_results
            if str(item.get("text") or "").strip()
        ]
        if not nonempty:
            ten_env.stop_test(
                _failure(f"{self.label}: no non-empty final asr_result")
            )
            return
        bad = [
            item
            for item in nonempty
            if item.get("language") != self.expected_language
        ]
        if bad:
            ten_env.stop_test(
                _failure(
                    f"{self.label}: unexpected language in finals: {bad}"
                )
            )
            return
        ten_env.stop_test()

    @override
    async def on_data(self, ten_env: AsyncTenEnvTester, data: Data) -> None:
        name = data.get_name()
        if name not in {
            "connection_status_changed",
            "asr_result",
            "asr_finalize_end",
            "error",
        }:
            return
        payload_json, _ = data.get_property_to_json(None)
        payload = json.loads(payload_json)

        if name == "error":
            ten_env.stop_test(
                _failure(
                    f"{self.label}: error data: {json.dumps(payload, ensure_ascii=False)}"
                )
            )
            return

        if name == "connection_status_changed":
            if payload.get("current") == "connected":
                self.connected.set()
            return

        if name == "asr_result" and payload.get("final") is True:
            self.final_results.append(payload)
            return

        if name == "asr_finalize_end":
            self._finish_success(ten_env)

    @override
    async def on_stop(self, _ten_env: AsyncTenEnvTester) -> None:
        for task in (self.sender_task, self.watchdog_task):
            if task is not None:
                task.cancel()
        if self.sender_task or self.watchdog_task:
            await asyncio.gather(
                *(task for task in (self.sender_task, self.watchdog_task) if task),
                return_exceptions=True,
            )


@pytest.mark.parametrize(
    "audio_name,label,expected_language,max_bytes",
    [
        ("16k_zn.pcm", "zh", "zh-CN", None),
        ("16k_en.pcm", "en", "en-US", None),
        ("16k_jp.pcm", "ja", "ja-JP", None),
    ],
)
@pytest.mark.skipif(
    os.environ.get(LIVE_TEST_ENV) != "1",
    reason="real Xfyun validation requires explicit opt-in",
)
def test_live_auto_detect_asr_result_language(
    audio_name, label, expected_language, max_bytes
):
    audio_dir = Path(
        os.environ.get("XFYUN_ASR_LIVE_AUDIO_DIR", str(DEFAULT_AUDIO_DIR))
    )
    audio_file = audio_dir / audio_name
    assert audio_file.is_file(), f"missing audio: {audio_file}"

    pcm = _load_pcm(audio_file)
    if max_bytes is not None:
        pcm = pcm[:max_bytes]

    tester = LiveAutoDetectTester(pcm, expected_language, label)
    tester.set_test_mode_single(
        "xfyun_asr_dialect_python",
        json.dumps(_live_property()),
    )
    error = tester.run()
    assert error is None, error.error_message() if error else ""