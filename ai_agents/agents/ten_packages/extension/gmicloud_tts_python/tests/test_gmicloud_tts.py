"""Fake-response tests for gmicloud_tts_python."""

from __future__ import annotations

import asyncio
import io
import json
import wave
from pathlib import Path

import pytest
from gmicloud_tts_python.config import GmicloudTTSConfig
from gmicloud_tts_python.extension import GmicloudTTSExtension
from gmicloud_tts_python.gmicloud_tts import (
    GmicloudTTSClient,
    build_payload,
    extract_audio_url,
    pcm_chunks,
    wav_to_pcm16_mono,
)
from ten_ai_base.struct import TTS2HttpResponseEventType

ROOT = Path(__file__).resolve().parents[1]


def make_wav(
    samples: list[int], sample_rate: int = 48000, channels: int = 1
) -> bytes:
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as wav_file:
        wav_file.setnchannels(channels)
        wav_file.setsampwidth(2)
        wav_file.setframerate(sample_rate)
        frames = b"".join(
            int(sample).to_bytes(2, "little", signed=True) for sample in samples
        )
        wav_file.writeframes(frames)
    return buffer.getvalue()


class FakeContent:
    def __init__(self, body: bytes) -> None:
        self.body = body

    async def iter_chunked(self, size: int):
        for index in range(0, len(self.body), size):
            yield self.body[index : index + size]


class FakeResponse:
    def __init__(
        self,
        status: int = 200,
        json_body: dict | None = None,
        body: bytes = b"",
        text_body: str = "",
    ) -> None:
        self.status = status
        self.json_body = json_body
        self.body = body
        self.text_body = text_body
        if not body and json_body is not None:
            body = json.dumps(json_body).encode()
        if not body and text_body:
            body = text_body.encode()
        self.body = body
        self.content = FakeContent(body)
        self.content_length = len(body) if body else None

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        return None

    async def json(self):
        if self.json_body is None:
            raise ValueError("not json")
        return self.json_body

    async def text(self):
        return self.text_body


class FakeSession:
    def __init__(self, posts=None, gets=None) -> None:
        self.posts = list(posts or [])
        self.gets = list(gets or [])
        self.post_calls = []
        self.get_calls = []

    def post(self, url, json=None, headers=None, **kwargs):
        self.post_calls.append((url, json, headers, kwargs))
        return self.posts.pop(0)

    def get(self, url, headers=None, **kwargs):
        self.get_calls.append((url, headers, kwargs))
        return self.gets.pop(0)


class FakeTenEnv:
    def __init__(self) -> None:
        self.errors = []

    def log_error(self, message, **_kwargs) -> None:
        self.errors.append(message)


def make_config(**params) -> GmicloudTTSConfig:
    values = {"api_key": "test-key", "poll_interval_secs": 0.001}
    values.update(params)
    config = GmicloudTTSConfig(params=values)
    config.validate()
    return config


async def collect(client: GmicloudTTSClient, text: str = "Hello"):
    return [event async for event in client.get(text, "request-1")]


def test_manifest_property_and_configs_are_valid_json() -> None:
    manifest = json.loads((ROOT / "manifest.json").read_text())
    assert manifest["name"] == "gmicloud_tts_python"
    assert manifest["api"]["property"]["properties"]["params"]["properties"][
        "sample_rate"
    ] == {"type": "int32"}
    for path in [
        ROOT / "property.json",
        *sorted((ROOT / "tests/configs").glob("*.json")),
    ]:
        json.loads(path.read_text())


def test_inworld_payload_defaults_and_extra_payload() -> None:
    payload = build_payload(
        "Hello",
        {
            "model": "inworld-tts-2",
            "speed": 1.25,
            "temperature": 0.4,
            "extra_payload": {"language": "en"},
        },
    )
    assert payload == {
        "text": "Hello",
        "audio_encoding": "WAV",
        "speaking_rate": 1.25,
        "voice_id": "Dennis",
        "temperature": 0.4,
        "language": "en",
    }


def test_minimax_payload_voice_and_speed() -> None:
    payload = build_payload(
        "Hello",
        {
            "model": "minimax-tts-speech-2.8-turbo",
            "voice": "Narrator",
            "speed": 0.9,
        },
    )
    assert payload == {
        "text": "Hello",
        "speed": 0.9,
        "format": "wav",
        "voice_id": "Narrator",
    }


def test_chatterbox_payload_requires_voice_uuid() -> None:
    with pytest.raises(ValueError, match="voice UUID"):
        build_payload("Hello", {"model": "Chatterbox-tts"})
    payload = build_payload(
        "Hello", {"model": "Chatterbox-tts", "voice": "voice-uuid"}
    )
    assert payload == {
        "data": "Hello",
        "voice_uuid": "voice-uuid",
        "output_format": "wav",
    }


def test_extra_payload_cannot_override_text() -> None:
    with pytest.raises(ValueError, match="must not override"):
        build_payload("Hello", {"extra_payload": {"text": "Other"}})


@pytest.mark.parametrize(
    "params",
    [
        {},
        {"api_key": ""},
        {"api_key": "key", "sample_rate": 12345},
        {"api_key": "key", "speed": 0},
        {"api_key": "key", "base_url": "http://console.gmicloud.ai"},
        {"api_key": "key", "base_url": "https://evil.test"},
        {"api_key": "key", "poll_attempts": 0},
        {"api_key": "key", "model": "Chatterbox-tts"},
        {"api_key": "key", "extra_payload": {"data": "x"}},
    ],
)
def test_invalid_config(params) -> None:
    with pytest.raises(ValueError):
        GmicloudTTSConfig(params=params).validate()


def test_extract_audio_url_shapes() -> None:
    assert extract_audio_url({"outcome": {"audio_url": "https://a.test/x.wav"}})
    assert extract_audio_url(
        {"outcome": {"media_urls": [{"url": "https://a.test/y.wav"}]}}
    )
    assert extract_audio_url({"outcome": {"media": ["https://a.test/z.wav"]}})
    assert extract_audio_url({"outcome": {}}) is None


def test_wav_downmix_resample_and_chunks() -> None:
    wav_bytes = make_wav([1000, 3000, -1000, 1000], 32000, channels=2)
    pcm = wav_to_pcm16_mono(wav_bytes, 16000)
    assert len(pcm) == 2
    assert int.from_bytes(pcm, "little", signed=True) == 2000
    assert [len(chunk) for chunk in pcm_chunks(b"x" * 2000, 48000)] == [
        1920,
        80,
    ]


def test_malformed_wav() -> None:
    with pytest.raises(RuntimeError, match="malformed WAV"):
        wav_to_pcm16_mono(b"not wav", 48000)


@pytest.mark.asyncio
async def test_empty_text_ends_without_http() -> None:
    session = FakeSession()
    client = GmicloudTTSClient(make_config(), FakeTenEnv(), session=session)
    assert await collect(client, "  ") == [
        (None, TTS2HttpResponseEventType.END)
    ]
    assert session.post_calls == []


@pytest.mark.asyncio
async def test_synchronous_success_chunks_and_no_auth_to_media_host() -> None:
    wav_bytes = make_wav([100] * 2000)
    session = FakeSession(
        posts=[
            FakeResponse(
                json_body={
                    "status": "success",
                    "request_id": "req-1",
                    "outcome": {"audio_url": "https://media.test/audio.wav"},
                }
            )
        ],
        gets=[FakeResponse(body=wav_bytes)],
    )
    client = GmicloudTTSClient(make_config(), FakeTenEnv(), session=session)
    events = await collect(client)
    assert [event for _chunk, event in events] == [
        TTS2HttpResponseEventType.RESPONSE,
        TTS2HttpResponseEventType.RESPONSE,
        TTS2HttpResponseEventType.RESPONSE,
        TTS2HttpResponseEventType.END,
    ]
    assert session.post_calls[0][2]["Authorization"] == "Bearer test-key"
    assert session.get_calls == [
        ("https://media.test/audio.wav", None, {"allow_redirects": False})
    ]


@pytest.mark.asyncio
async def test_queued_success_polls_then_downloads() -> None:
    wav_bytes = make_wav([200] * 100)
    session = FakeSession(
        posts=[
            FakeResponse(
                json_body={
                    "status": "dispatched",
                    "request_id": "req-2",
                    "outcome": {},
                }
            )
        ],
        gets=[
            FakeResponse(
                json_body={
                    "status": "processing",
                    "request_id": "req-2",
                    "outcome": {},
                }
            ),
            FakeResponse(
                json_body={
                    "status": "success",
                    "request_id": "req-2",
                    "outcome": {
                        "media_urls": [{"url": "https://media.test/q.wav"}]
                    },
                }
            ),
            FakeResponse(body=wav_bytes),
        ],
    )
    client = GmicloudTTSClient(make_config(), FakeTenEnv(), session=session)
    events = await collect(client)
    assert events[-1] == (None, TTS2HttpResponseEventType.END)
    assert len(session.get_calls) == 3


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "event"),
    [
        (401, TTS2HttpResponseEventType.INVALID_KEY_ERROR),
        (402, TTS2HttpResponseEventType.ERROR),
        (429, TTS2HttpResponseEventType.ERROR),
        (500, TTS2HttpResponseEventType.ERROR),
    ],
)
async def test_http_error_mapping(status, event) -> None:
    session = FakeSession(
        posts=[FakeResponse(status=status, text_body="vendor error")]
    )
    client = GmicloudTTSClient(make_config(), FakeTenEnv(), session=session)
    events = await collect(client)
    assert len(events) == 1
    assert events[0][1] == event
    assert f"HTTP {status}".encode() in events[0][0]


@pytest.mark.asyncio
async def test_malformed_audio_is_terminal_error() -> None:
    session = FakeSession(
        posts=[
            FakeResponse(
                json_body={
                    "status": "success",
                    "outcome": {"audio_url": "https://media.test/bad.wav"},
                }
            )
        ],
        gets=[FakeResponse(body=b"bad")],
    )
    client = GmicloudTTSClient(make_config(), FakeTenEnv(), session=session)
    events = await collect(client)
    assert events[0][1] == TTS2HttpResponseEventType.ERROR
    assert b"malformed WAV" in events[0][0]


@pytest.mark.asyncio
async def test_cancellation_during_polling_flushes() -> None:
    session = FakeSession(
        posts=[
            FakeResponse(
                json_body={
                    "status": "queued",
                    "request_id": "req-3",
                    "outcome": {},
                }
            )
        ],
        gets=[
            FakeResponse(
                json_body={
                    "status": "processing",
                    "request_id": "req-3",
                    "outcome": {},
                }
            )
        ]
        * 20,
    )
    config = make_config(poll_interval_secs=0.05, poll_attempts=20)
    client = GmicloudTTSClient(config, FakeTenEnv(), session=session)

    async def run():
        return [event async for event in client.get("Hello", "request-1")]

    task = asyncio.create_task(run())
    await asyncio.sleep(0.02)
    await client.cancel()
    assert await task == [(None, TTS2HttpResponseEventType.FLUSH)]


@pytest.mark.asyncio
async def test_model_and_voice_switching() -> None:
    wav_bytes = make_wav([300] * 100)
    session = FakeSession(
        posts=[
            FakeResponse(
                json_body={
                    "status": "success",
                    "outcome": {"audio_url": "https://media.test/a.wav"},
                }
            ),
            FakeResponse(
                json_body={
                    "status": "success",
                    "outcome": {"audio_url": "https://media.test/b.wav"},
                }
            ),
        ],
        gets=[FakeResponse(body=wav_bytes), FakeResponse(body=wav_bytes)],
    )
    config = make_config(model="inworld-tts-2", voice="Alex")
    client = GmicloudTTSClient(config, FakeTenEnv(), session=session)
    await collect(client)
    config.params["model"] = "minimax-tts-speech-2.8-turbo"
    config.params["voice"] = "English_expressive_narrator"
    await collect(client)
    assert session.post_calls[0][1]["payload"]["voice_id"] == "Alex"
    assert session.post_calls[1][1]["model"] == "minimax-tts-speech-2.8-turbo"
    assert session.post_calls[1][1]["payload"]["voice_id"] == (
        "English_expressive_narrator"
    )
    assert client.get_extra_metadata() == {
        "model": "minimax-tts-speech-2.8-turbo",
        "voice": "English_expressive_narrator",
    }


@pytest.mark.asyncio
async def test_extension_contract() -> None:
    extension = GmicloudTTSExtension("tts")
    config = await extension.create_config(
        json.dumps({"params": {"api_key": "test-key", "sample_rate": 16000}})
    )
    assert extension.vendor() == "gmicloud"
    assert extension.synthesize_audio_sample_rate() == 16000
    client = await extension.create_client(config, FakeTenEnv())
    assert isinstance(client, GmicloudTTSClient)
    await client.clean()


def test_extra_payload_cannot_override_voice_or_format() -> None:
    for key in ("voice_id", "voice_uuid", "format", "output_format", "speed"):
        with pytest.raises(ValueError, match="reserved fields"):
            build_payload("Hello", {"extra_payload": {key: "x"}})


@pytest.mark.parametrize(
    "params",
    [
        {"api_key": "key", "sample_rate": 48000.0},
        {"api_key": "key", "temperature": 2.1},
        {"api_key": "key", "timestamp_type": "sentence"},
        {"api_key": "key", "base_url": "https://console.gmicloud.ai/path"},
        {"api_key": "key", "base_url": "https://user:pass@console.gmicloud.ai"},
        {
            "api_key": "key",
            "model": "minimax-tts-speech-2.8-turbo",
            "speed": 2.1,
        },
    ],
)
def test_more_invalid_config(params) -> None:
    with pytest.raises(ValueError):
        GmicloudTTSConfig(params=params).validate()


def test_config_to_str_redacts_secrets() -> None:
    config = make_config(
        extra_payload={"nested": {"api_token": "secret-value"}}
    )
    text = config.to_str()
    assert "test-key" not in text
    assert "secret-value" not in text


def test_wav_24_bit_decode() -> None:
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as wav_file:
        wav_file.setnchannels(1)
        wav_file.setsampwidth(3)
        wav_file.setframerate(48000)
        wav_file.writeframes((1000 << 8).to_bytes(3, "little", signed=True))
    pcm = wav_to_pcm16_mono(buffer.getvalue(), 48000)
    assert int.from_bytes(pcm, "little", signed=True) == 1000


@pytest.mark.asyncio
async def test_cancelled_queue_status_is_terminal() -> None:
    session = FakeSession(
        posts=[
            FakeResponse(
                json_body={
                    "status": "queued",
                    "request_id": "req-4",
                    "outcome": {},
                }
            )
        ],
        gets=[
            FakeResponse(
                json_body={
                    "status": "cancelled",
                    "request_id": "req-4",
                    "outcome": {},
                }
            )
        ],
    )
    client = GmicloudTTSClient(make_config(), FakeTenEnv(), session=session)
    events = await collect(client)
    assert events[0][1] == TTS2HttpResponseEventType.ERROR
    assert len(session.get_calls) == 1


@pytest.mark.asyncio
async def test_http_error_redacts_api_key() -> None:
    session = FakeSession(
        posts=[
            FakeResponse(
                status=500, text_body="failed for test-key " + "x" * 600
            )
        ]
    )
    env = FakeTenEnv()
    client = GmicloudTTSClient(make_config(), env, session=session)
    events = await collect(client)
    assert b"test-key" not in events[0][0]
    assert "test-key" not in env.errors[0]
    assert len(events[0][0]) < 600


@pytest.mark.asyncio
async def test_http_audio_url_rejected() -> None:
    session = FakeSession(
        posts=[
            FakeResponse(
                json_body={
                    "status": "success",
                    "outcome": {"audio_url": "http://media.test/audio.wav"},
                }
            )
        ]
    )
    client = GmicloudTTSClient(make_config(), FakeTenEnv(), session=session)
    events = await collect(client)
    assert events[0][1] == TTS2HttpResponseEventType.ERROR
    assert session.get_calls == []


def test_wav_rejects_absurd_source_rate() -> None:
    with pytest.raises(RuntimeError, match="outside supported bounds"):
        wav_to_pcm16_mono(make_wav([100] * 10, sample_rate=1), 48000)


@pytest.mark.asyncio
async def test_download_rejects_private_host_and_redirects_off() -> None:
    session = FakeSession(
        posts=[
            FakeResponse(
                json_body={
                    "status": "success",
                    "outcome": {"audio_url": "https://127.0.0.1/audio.wav"},
                }
            )
        ]
    )
    client = GmicloudTTSClient(make_config(), FakeTenEnv(), session=session)
    events = await collect(client)
    assert events[-1][1] == TTS2HttpResponseEventType.ERROR
    assert session.post_calls[0][3] == {"allow_redirects": False}
    assert session.get_calls == []


@pytest.mark.parametrize(
    "params",
    [
        {"api_key": "key", "sampleRate": 16000},
        {"api_key": "key with space"},
        {"api_key": "key", "poll_attempts": 1001},
        {"api_key": "key", "timeout_secs": 601},
        {"api_key": "key", "extra_payload": {"Text": "x"}},
        {"api_key": "key", "extra_payload": {"x": float("nan")}},
    ],
)
def test_invalid_config_hardening(params) -> None:
    with pytest.raises(ValueError):
        GmicloudTTSConfig(params=params).validate()


def test_config_redaction_wide_keys() -> None:
    config = make_config(
        extra_payload={"auth": "s1", "nested": {"x-api-key": "s2"}}
    )
    text = config.to_str()
    assert "s1" not in text
    assert "s2" not in text
    assert "test-key" not in text


@pytest.mark.asyncio
async def test_uppercase_success_status_with_url() -> None:
    wav_bytes = make_wav([100] * 100)
    session = FakeSession(
        posts=[
            FakeResponse(
                json_body={
                    "status": "SUCCESS",
                    "outcome": {"audio_url": "https://media.test/a.wav"},
                }
            )
        ],
        gets=[FakeResponse(body=wav_bytes)],
    )
    client = GmicloudTTSClient(make_config(), FakeTenEnv(), session=session)
    events = await collect(client)
    assert events[-1][1] == TTS2HttpResponseEventType.END
