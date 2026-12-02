import asyncio
import json
import os
from pathlib import Path
import time
import unicodedata
from unittest.mock import patch
import wave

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

from yating_asr_python.client import YatingASRClient, YatingClientError
from yating_asr_python.extension import YatingASRExtension

LIVE_TEST_ENV = "YATING_ASR_LIVE_TEST"
LIVE_KEY_FILE_ENV = "YATING_ASR_LIVE_KEY_FILE"
LIVE_AUDIO_FILE_ENV = "YATING_ASR_LIVE_AUDIO_FILE"
LIVE_EXPECTED_KEYWORDS_ENV = "YATING_ASR_LIVE_EXPECTED_KEYWORDS"
SESSION_ID = "yating-live-taiwanese-news"
FINALIZE_ID = "yating-live-finalize"
SAMPLE_RATE = 16_000
BYTES_PER_SAMPLE = 2
BYTES_PER_SECOND = SAMPLE_RATE * BYTES_PER_SAMPLE
SAMPLES_PER_FRAME = 320
FRAME_BYTES = SAMPLES_PER_FRAME * BYTES_PER_SAMPLE


def _failure(message: str) -> TenError:
    return TenError.create(
        error_code=TenErrorCode.ErrorCodeGeneric,
        error_message=message,
    )


def _normalize(value: str) -> str:
    normalized = unicodedata.normalize("NFKC", value).casefold()
    return "".join(character for character in normalized if character.isalnum())


def _load_live_audio(audio_file: Path) -> bytes:
    if audio_file.suffix.lower() != ".wav":
        raise ValueError("live audio must be a WAV file")
    try:
        with wave.open(str(audio_file), "rb") as wav_file:
            if wav_file.getcomptype() != "NONE":
                raise ValueError("WAV must contain uncompressed PCM")
            if wav_file.getframerate() != SAMPLE_RATE:
                raise ValueError("WAV sample rate must be 16000 Hz")
            if wav_file.getnchannels() != 1:
                raise ValueError("WAV must be mono")
            if wav_file.getsampwidth() != BYTES_PER_SAMPLE:
                raise ValueError("WAV samples must be signed 16-bit PCM")
            pcm = wav_file.readframes(wav_file.getnframes())
    except (EOFError, wave.Error) as error:
        raise ValueError("live audio must be a valid WAV file") from error
    if not pcm:
        raise ValueError("live audio must not be empty")
    if len(pcm) % BYTES_PER_SAMPLE:
        raise ValueError("PCM16 audio length must be divisible by two")
    return pcm


def _load_live_api_key(key_file: Path) -> str:
    try:
        api_key = key_file.read_text(encoding="utf-8").strip()
    except OSError as error:
        raise ValueError("Yating API key file is unavailable") from error
    if not api_key:
        raise ValueError("Yating API key file is empty")
    if "\n" in api_key or "\r" in api_key:
        raise ValueError("Yating API key file must contain exactly one line")
    return api_key


def _property(api_key: str) -> dict:
    return {
        "auto_connect": True,
        "url": "wss://asr.api.yating.tw/ws/v1/",
        "params": {
            "api_key": api_key,
            "token_url": "https://asr.api.yating.tw/v1/token",
            "pipeline": "asr-zh-tw-std",
            "language": "zh-TW",
            "chunk_size_bytes": 2000,
            "finalize_mode": "empty_frame_then_reconnect",
            "connect_timeout_ms": 15_000,
            "finalize_timeout_ms": 20_000,
            "reconnect_initial_delay_ms": 10_000,
            "reconnect_max_delay_ms": 10_000,
            "max_reconnect_attempts": 1,
        },
    }


class LiveYatingTester(AsyncExtensionTester):
    def __init__(self, pcm: bytes, expected_keywords: tuple[str, ...]) -> None:
        super().__init__()
        self.pcm = pcm
        self.expected_keywords = expected_keywords
        self.connected = asyncio.Event()
        self.sender_task: asyncio.Task[None] | None = None
        self.watchdog_task: asyncio.Task[None] | None = None
        self.final_transcripts: list[str] = []
        self.languages: list[str] = []
        self.statuses: list[str] = []
        self.elapsed_stream_seconds = 0.0
        self.finalize_end_received = False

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
            await asyncio.wait_for(self.connected.wait(), timeout=20)
        except asyncio.TimeoutError:
            ten_env.stop_test(_failure("Yating did not reach connected state"))
            return

        started = time.monotonic()
        sent_bytes = 0
        for offset in range(0, len(self.pcm), FRAME_BYTES):
            payload = self.pcm[offset : offset + FRAME_BYTES]
            error = await ten_env.send_audio_frame(self._audio_frame(payload))
            if error is not None:
                ten_env.stop_test(
                    _failure("failed to send live PCM frame into TEN")
                )
                return
            sent_bytes += len(payload)
            target = started + sent_bytes / BYTES_PER_SECOND
            await asyncio.sleep(max(0, target - time.monotonic()))
        self.elapsed_stream_seconds = time.monotonic() - started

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
            ten_env.stop_test(_failure("failed to send live asr_finalize"))

    async def _watchdog(self, ten_env: AsyncTenEnvTester) -> None:
        audio_seconds = len(self.pcm) / BYTES_PER_SECOND
        await asyncio.sleep(audio_seconds + 45)
        ten_env.stop_test(
            _failure("live Yating validation exceeded hard watchdog")
        )

    @override
    async def on_start(self, ten_env: AsyncTenEnvTester) -> None:
        self.sender_task = asyncio.create_task(
            self._stream_and_finalize(ten_env)
        )
        self.watchdog_task = asyncio.create_task(self._watchdog(ten_env))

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
            vendor = payload.get("vendor_info") or {}
            ten_env.stop_test(
                _failure(
                    "Yating live error: "
                    f"code={vendor.get('code') or payload.get('code')} "
                    f"message={vendor.get('message') or payload.get('message')}"
                )
            )
            return

        if name == "connection_status_changed":
            current = payload.get("current")
            if isinstance(current, str):
                self.statuses.append(current)
            if current == "connected":
                self.connected.set()
            return

        if name == "asr_result" and payload.get("final") is True:
            text = payload.get("text")
            if isinstance(text, str) and text.strip():
                self.final_transcripts.append(text.strip())
            language = payload.get("language")
            if isinstance(language, str):
                self.languages.append(language)
            return

        if name == "asr_finalize_end":
            self.finalize_end_received = True
            transcript = _normalize("".join(self.final_transcripts))
            matches = [
                keyword
                for keyword in self.expected_keywords
                if _normalize(keyword) in transcript
            ]
            if not self.final_transcripts:
                ten_env.stop_test(
                    _failure("Yating returned no non-empty final text")
                )
            elif not matches:
                ten_env.stop_test(
                    _failure(
                        "Yating final text did not match the Taiwanese news topic"
                    )
                )
            elif any(language != "zh-TW" for language in self.languages):
                ten_env.stop_test(
                    _failure("Yating result language was not zh-TW")
                )
            else:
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


def _write_wav(
    path: Path,
    *,
    sample_rate: int = SAMPLE_RATE,
    channels: int = 1,
    sample_width: int = BYTES_PER_SAMPLE,
) -> bytes:
    pcm = b"\x01\x02" * SAMPLES_PER_FRAME
    with wave.open(str(path), "wb") as wav_file:
        wav_file.setframerate(sample_rate)
        wav_file.setnchannels(channels)
        wav_file.setsampwidth(sample_width)
        wav_file.writeframes(pcm)
    return pcm


def test_live_wav_loader_strips_header_and_accepts_yating_audio_format(
    tmp_path,
):
    path = tmp_path / "taiwanese.wav"
    pcm = _write_wav(path)

    assert _load_live_audio(path) == pcm


@pytest.mark.parametrize(
    "parameters,match",
    [
        ({"sample_rate": 8_000}, "16000"),
        ({"channels": 2}, "mono"),
        ({"sample_width": 1}, "16-bit"),
    ],
)
def test_live_wav_loader_rejects_audio_that_would_waste_a_request(
    tmp_path, parameters, match
):
    path = tmp_path / "invalid.wav"
    _write_wav(path, **parameters)

    with pytest.raises(ValueError, match=match):
        _load_live_audio(path)


def test_live_transcript_normalization_supports_taiwanese_keywords():
    transcript = _normalize("南投縣，鄉土教材！")

    assert _normalize("南投縣") in transcript
    assert _normalize("鄉土 教材") in transcript


def test_live_audio_preflight_rejects_unverifiable_raw_pcm(tmp_path):
    path = tmp_path / "taiwanese.pcm"
    path.write_bytes(b"\x01\x02" * SAMPLES_PER_FRAME)

    with pytest.raises(ValueError, match="WAV"):
        _load_live_audio(path)


def test_missing_live_api_key_error_does_not_disclose_path(tmp_path):
    key_file = tmp_path / "private-yating-credential"

    with pytest.raises(ValueError) as error:
        _load_live_api_key(key_file)

    assert "API key file is unavailable" in str(error.value)
    assert str(key_file) not in str(error.value)


@pytest.mark.skipif(
    os.environ.get(LIVE_TEST_ENV) != "1",
    reason="real Yating validation requires explicit opt-in",
)
def test_live_taiwanese_wav_through_ten_to_yating(ten_runtime_app, monkeypatch):
    del ten_runtime_app
    key_file_value = os.environ.get(LIVE_KEY_FILE_ENV, "")
    assert key_file_value, f"{LIVE_KEY_FILE_ENV} is required"
    key_file = Path(key_file_value)
    audio_file_value = os.environ.get(LIVE_AUDIO_FILE_ENV, "")
    assert audio_file_value, f"{LIVE_AUDIO_FILE_ENV} is required"
    audio_file = Path(audio_file_value)
    assert audio_file.is_file(), f"audio file does not exist: {audio_file}"
    keyword_value = os.environ.get(LIVE_EXPECTED_KEYWORDS_ENV, "")
    expected_keywords = tuple(
        keyword.strip()
        for keyword in keyword_value.split(",")
        if keyword.strip()
    )
    assert expected_keywords, f"{LIVE_EXPECTED_KEYWORDS_ENV} is required"
    pcm = _load_live_audio(audio_file)
    api_key = _load_live_api_key(key_file)

    monkeypatch.delenv("YATING_ASR_TEST_MODE", raising=False)
    monkeypatch.delenv("YATING_ASR_API_KEY", raising=False)
    tester = LiveYatingTester(pcm, expected_keywords)
    tester.set_test_mode_single(
        "yating_asr_python",
        json.dumps(_property(api_key)),
    )

    token_requests = 0
    request_token = YatingASRClient._request_token

    async def request_one_token_only(client, timeout_seconds):
        nonlocal token_requests
        token_requests += 1
        if token_requests > 1:
            raise YatingClientError(
                "live_token_budget_exhausted",
                "Blocked a second token request during live validation",
                retryable=False,
            )
        return await request_token(client, timeout_seconds)

    with (
        patch.object(
            YatingASRClient,
            "_request_token",
            request_one_token_only,
        ),
        patch.object(
            YatingASRExtension,
            "_schedule_reconnect",
            autospec=True,
        ),
    ):
        error = tester.run()

    transcript = "".join(tester.final_transcripts)
    keyword_matches = {
        keyword: _normalize(keyword) in _normalize(transcript)
        for keyword in expected_keywords
    }
    print(
        json.dumps(
            {
                "token_requests": token_requests,
                "audio_seconds": round(len(pcm) / BYTES_PER_SECOND, 3),
                "stream_seconds": round(tester.elapsed_stream_seconds, 3),
                "connection_statuses": tester.statuses,
                "finalize_end_received": tester.finalize_end_received,
                "keyword_matches": keyword_matches,
                "final_transcript": transcript,
            },
            ensure_ascii=False,
        )
    )
    assert error is None, error.error_message() if error else ""
    assert token_requests == 1
    assert tester.finalize_end_received
    assert tester.final_transcripts
    assert all(language == "zh-TW" for language in tester.languages)
    assert any(keyword_matches.values())
