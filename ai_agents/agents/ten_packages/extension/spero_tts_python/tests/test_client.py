"""HTTP client streaming tests for Spero TTS."""

from __future__ import annotations

import asyncio
import json
import struct
from unittest.mock import MagicMock, patch

import httpx
from spero_tts_python.config import SperoTTSConfig
from spero_tts_python.spero_tts import SperoTTSClient, chunk_streaming_text
from ten_ai_base.struct import TTS2HttpResponseEventType


def _make_client(
    handler,
    *,
    params: dict | None = None,
    headers: dict | None = None,
) -> SperoTTSClient:
    config = SperoTTSConfig(
        headers=headers or {},
        params={"api_key": "spero-test-key", **(params or {})},
    )
    config.update_params()
    config.validate()
    http_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    with patch(
        "spero_tts_python.spero_tts.AsyncClient",
        return_value=http_client,
    ):
        return SperoTTSClient(config, MagicMock())


def test_streaming_request_headers_payload_and_pcm_alignment():
    captured: list[httpx.Request] = []
    # 5 bytes + 3 bytes = 8 bytes (4 PCM16 samples), split across odd boundary
    chunk1 = b"\x01\x02\x03\x04\x05"
    chunk2 = b"\x06\x07\x08"

    class _StreamBody(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield chunk1
            yield chunk2

    def handle(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        return httpx.Response(200, stream=_StreamBody())

    async def _run():
        client = _make_client(
            handle,
            params={
                "voice": "spero-m1",
                "zero_data_retention": True,
                "speed": 1.05,
                "sample_rate": 16000,
            },
        )
        try:
            return [e async for e in client.get("Hello world.", "req-1")]
        finally:
            await client.clean()

    events = asyncio.run(_run())

    assert len(captured) == 1
    req = captured[0]
    assert req.method == "POST"
    assert str(req.url) == "https://api.spero.audio/v1/audio/speech"
    assert req.headers["Authorization"] == "Bearer spero-test-key"
    assert req.headers["X-Data-Retention"] == "zero"

    body = json.loads(req.content)
    assert body == {
        "model": "spero-v1",
        "voice": "spero-m1",
        "response_format": "pcm",
        "stream": True,
        "input": "Hello world.",
    }
    assert "speed" not in body
    assert "sample_rate" not in body
    assert "api_key" not in body

    assert events == [
        (b"\x01\x02\x03\x04", TTS2HttpResponseEventType.RESPONSE),
        (b"\x05\x06\x07\x08", TTS2HttpResponseEventType.RESPONSE),
        (None, TTS2HttpResponseEventType.END),
    ]


def test_wav_streaming_strips_riff_header():
    pcm_payload = b"\x10\x20\x30\x40" * 4
    riff_header = (
        b"RIFF"
        + struct.pack("<I", 36 + len(pcm_payload))
        + b"WAVEfmt "
        + struct.pack("<IHHIIHH", 16, 1, 1, 24000, 48000, 2, 16)
        + b"data"
        + struct.pack("<I", len(pcm_payload))
    )

    def handle(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=riff_header + pcm_payload)

    async def _run():
        client = _make_client(
            handle, params={"response_format": "wav", "stream": True}
        )
        try:
            return [e async for e in client.get("Test wav.", "req-wav")]
        finally:
            await client.clean()

    events = asyncio.run(_run())
    assert events == [
        (pcm_payload, TTS2HttpResponseEventType.RESPONSE),
        (None, TTS2HttpResponseEventType.END),
    ]


def test_streaming_chunks_long_and_multi_paragraph_text():
    captured_inputs: list[str] = []

    def handle(request: httpx.Request) -> httpx.Response:
        captured_inputs.append(json.loads(request.content)["input"])
        return httpx.Response(200, content=b"\x00\x01\x02\x03")

    long_para = " ".join(["Hello world."] * 70)  # > 600 chars
    text = f"{long_para}\n\nSecond paragraph."

    async def _run():
        client = _make_client(handle)
        try:
            return [e async for e in client.get(text, "req-long")]
        finally:
            await client.clean()

    events = asyncio.run(_run())
    assert len(captured_inputs) >= 3
    assert all(len(seg) <= 600 for seg in captured_inputs)
    assert all("\n" not in seg for seg in captured_inputs)
    assert captured_inputs[-1] == "Second paragraph."
    assert events[-1] == (None, TTS2HttpResponseEventType.END)


def test_chunk_streaming_text_handles_empty_and_overlong_word():
    assert chunk_streaming_text("   ") == []
    chunks = chunk_streaming_text("a" * 650, max_chars=600)
    assert chunks == ["a" * 600, "a" * 50]


def test_http_401_yields_invalid_key_error():
    def handle(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            401,
            json={
                "error": {
                    "message": "Invalid API key",
                    "code": "invalid_api_key",
                }
            },
        )

    async def _run():
        client = _make_client(handle)
        try:
            return [e async for e in client.get("Hello", "req-401")]
        finally:
            await client.clean()

    events = asyncio.run(_run())
    assert events == [
        (b"Invalid API key", TTS2HttpResponseEventType.INVALID_KEY_ERROR)
    ]


def test_http_429_yields_non_fatal_error():
    def handle(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            429, json={"error": {"message": "Rate limit exceeded"}}
        )

    async def _run():
        client = _make_client(handle)
        try:
            return [e async for e in client.get("Hello", "req-429")]
        finally:
            await client.clean()

    events = asyncio.run(_run())
    assert events == [(b"Rate limit exceeded", TTS2HttpResponseEventType.ERROR)]


def test_cancel_yields_flush():
    def handle(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"\x01\x02\x03\x04")

    async def _run():
        client = _make_client(handle)

        async def _collect():
            out = []
            async for event in client.get("Hello", "req-cancel"):
                out.append(event)
                await client.cancel()
            return out

        try:
            return await _collect()
        finally:
            await client.clean()

    events = asyncio.run(_run())
    assert events == [(b"\x01\x02\x03\x04", TTS2HttpResponseEventType.RESPONSE)]
