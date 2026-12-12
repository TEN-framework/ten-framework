#
# This file is part of TEN Framework, an open source project.
# Licensed under the Apache License, Version 2.0.
# See the LICENSE file for more information.
#
"""Spero TTS HTTP streaming client using httpx."""

from __future__ import annotations

import json
import re
import ssl
import time
from collections.abc import AsyncIterator
from typing import Any

import certifi
import httpcore  # noqa: F401  # pylint: disable=unused-import
import httpx  # noqa: F401  # pylint: disable=unused-import
from httpx import AsyncClient, Limits, Timeout
from ten_ai_base.const import LOG_CATEGORY_VENDOR
from ten_ai_base.struct import TTS2HttpResponseEventType
from ten_ai_base.tts2_http import AsyncTTS2HttpClient
from ten_runtime import AsyncTenEnv

from .config import SPERO_STREAMING_MAX_CHARS, SperoTTSConfig

_GLOBAL_SSL_CONTEXT = ssl.create_default_context(cafile=certifi.where())

BYTES_PER_SAMPLE = 2
NUMBER_OF_CHANNELS = 1
_SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?])\s+")


def chunk_streaming_text(
    text: str, max_chars: int = SPERO_STREAMING_MAX_CHARS
) -> list[str]:
    """Split text into single-paragraph chunks of at most ``max_chars``."""
    stripped = text.strip()
    if not stripped:
        return []

    chunks: list[str] = []
    paragraphs = [p.strip() for p in re.split(r"\n+", stripped) if p.strip()]
    for paragraph in paragraphs:
        if len(paragraph) <= max_chars:
            chunks.append(paragraph)
            continue

        current = ""
        for sentence in _SENTENCE_SPLIT_RE.split(paragraph):
            sentence = sentence.strip()
            if not sentence:
                continue
            if len(sentence) > max_chars:
                if current:
                    chunks.append(current)
                    current = ""
                chunks.extend(_split_long_segment(sentence, max_chars))
                continue

            candidate = f"{current} {sentence}".strip() if current else sentence
            if len(candidate) <= max_chars:
                current = candidate
            else:
                if current:
                    chunks.append(current)
                current = sentence
        if current:
            chunks.append(current)

    return chunks


def _split_long_segment(segment: str, max_chars: int) -> list[str]:
    words = segment.split()
    out: list[str] = []
    current = ""
    for word in words:
        if len(word) > max_chars:
            if current:
                out.append(current)
                current = ""
            for idx in range(0, len(word), max_chars):
                out.append(word[idx : idx + max_chars])
            continue
        candidate = f"{current} {word}".strip() if current else word
        if len(candidate) <= max_chars:
            current = candidate
        else:
            out.append(current)
            current = word
    if current:
        out.append(current)
    return out


class _WavHeaderStripper:
    """Strip RIFF/WAV header chunks from a streaming WAV response."""

    def __init__(self) -> None:
        self._buf = bytearray()
        self.header_done = False

    def feed(self, chunk: bytes) -> bytes:
        if self.header_done:
            return chunk
        self._buf.extend(chunk)
        if len(self._buf) < 12:
            return b""
        if self._buf[:4] != b"RIFF" or self._buf[8:12] != b"WAVE":
            # Not a RIFF/WAVE header; treat stream as raw PCM.
            self.header_done = True
            out = bytes(self._buf)
            self._buf.clear()
            return out

        offset = 12
        while offset + 8 <= len(self._buf):
            subchunk_id = self._buf[offset : offset + 4]
            subchunk_size = int.from_bytes(
                self._buf[offset + 4 : offset + 8], "little"
            )
            if subchunk_id == b"data":
                self.header_done = True
                pcm = bytes(self._buf[offset + 8 :])
                self._buf.clear()
                return pcm
            next_offset = offset + 8 + subchunk_size + (subchunk_size & 1)
            if next_offset > len(self._buf):
                return b""
            offset = next_offset
        return b""


class SperoTTSClient(AsyncTTS2HttpClient):
    """Spero HTTP streaming TTS client for ``POST /v1/audio/speech``."""

    def __init__(self, config: SperoTTSConfig, ten_env: AsyncTenEnv):
        super().__init__()
        self.config = config
        self.ten_env: AsyncTenEnv = ten_env
        self._is_cancelled = False

        api_key = str(self.config.params.get("api_key", "") or "").strip()
        default_headers: dict[str, str] = {
            "Content-Type": "application/json",
        }
        if api_key:
            default_headers["Authorization"] = f"Bearer {api_key}"
        if self.config.zero_data_retention:
            default_headers["X-Data-Retention"] = "zero"

        self.headers: dict[str, str] = {
            **default_headers,
            **{
                str(k): str(v)
                for k, v in self.config.headers.items()
                if v is not None
            },
        }

        start_time = time.time()
        self.client = AsyncClient(
            timeout=Timeout(timeout=60.0),
            limits=Limits(
                max_connections=100,
                max_keepalive_connections=20,
                keepalive_expiry=600.0,
            ),
            http2=True,
            verify=_GLOBAL_SSL_CONTEXT,
        )
        elapsed_ms = (time.time() - start_time) * 1000
        ten_env.log_debug(f"http client initialized in {elapsed_ms:.2f}ms")
        ten_env.log_info(
            f"SperoTTS initialized with endpoint: {self.config.url}"
        )

    async def cancel(self) -> None:
        """Cancel the current TTS request."""
        self.ten_env.log_debug("SperoTTS: cancel() called.")
        self._is_cancelled = True

    def _build_payload(self, text_segment: str) -> dict[str, Any]:
        payload = {**self.config.params}
        payload.pop("api_key", None)
        payload.pop("base_url", None)
        payload.pop("url", None)
        payload.pop("zero_data_retention", None)

        stream = bool(payload.get("stream", True))
        payload["stream"] = stream
        if stream:
            payload.pop("speed", None)
            payload.pop("sample_rate", None)

        payload["input"] = text_segment
        return payload

    @staticmethod
    def _parse_error_response(error_body: bytes) -> tuple[str, str | None]:
        try:
            error_data = json.loads(error_body)
            error_info = error_data.get("error", error_data)
            if isinstance(error_info, dict):
                msg = error_info.get("message", str(error_data))
                code = error_info.get("code")
            else:
                msg = str(error_info)
                code = None
        except Exception:
            msg = error_body.decode("utf-8", errors="replace")
            code = None

        if not isinstance(msg, str):
            msg = json.dumps(msg, ensure_ascii=False)
        return msg, code

    async def get(
        self, text: str, request_id: str
    ) -> AsyncIterator[tuple[bytes | None, TTS2HttpResponseEventType]]:
        """Synthesize ``text`` via Spero ``/v1/audio/speech``."""
        self._is_cancelled = False

        if not text.strip():
            self.ten_env.log_warn(
                f"SperoTTS: empty text for request_id: {request_id}.",
                category=LOG_CATEGORY_VENDOR,
            )
            yield None, TTS2HttpResponseEventType.END
            return

        stream = bool(self.config.params.get("stream", True))
        response_format = str(
            self.config.params.get("response_format", "pcm")
        ).lower()
        segments = chunk_streaming_text(text) if stream else [text]

        try:
            frame_align = BYTES_PER_SAMPLE * NUMBER_OF_CHANNELS
            for segment in segments:
                if self._is_cancelled:
                    yield None, TTS2HttpResponseEventType.FLUSH
                    return

                payload = self._build_payload(segment)
                wav_stripper = (
                    _WavHeaderStripper() if response_format == "wav" else None
                )
                cache_audio_bytes = bytearray()

                async with self.client.stream(
                    "POST",
                    self.config.url,  # type: ignore[arg-type]
                    headers=self.headers,
                    json=payload,
                ) as response:
                    if self._is_cancelled:
                        yield None, TTS2HttpResponseEventType.FLUSH
                        return

                    if response.status_code != 200:
                        error_body = await response.aread()
                        error_msg, error_code = self._parse_error_response(
                            error_body
                        )
                        self.ten_env.log_error(
                            f"vendor_error: HTTP {response.status_code}: "
                            f"{error_msg} for request_id: {request_id}",
                            category=LOG_CATEGORY_VENDOR,
                        )
                        if (
                            response.status_code in (401, 403)
                            or error_code == "invalid_api_key"
                        ):
                            yield (
                                error_msg.encode("utf-8"),
                                TTS2HttpResponseEventType.INVALID_KEY_ERROR,
                            )
                        else:
                            yield (
                                error_msg.encode("utf-8"),
                                TTS2HttpResponseEventType.ERROR,
                            )
                        return

                    async for chunk in response.aiter_bytes():
                        if self._is_cancelled:
                            yield None, TTS2HttpResponseEventType.FLUSH
                            return

                        if wav_stripper is not None:
                            chunk = wav_stripper.feed(chunk)
                            if not chunk:
                                continue

                        if cache_audio_bytes:
                            chunk = bytes(cache_audio_bytes) + chunk
                            cache_audio_bytes.clear()

                        left_size = len(chunk) % frame_align
                        if left_size > 0:
                            cache_audio_bytes.extend(chunk[-left_size:])
                            chunk = chunk[:-left_size]

                        if chunk:
                            yield (
                                bytes(chunk),
                                TTS2HttpResponseEventType.RESPONSE,
                            )

            if not self._is_cancelled:
                yield None, TTS2HttpResponseEventType.END
        except Exception as exc:
            error_message = str(exc)
            self.ten_env.log_error(
                f"vendor_error: {error_message} for request_id: {request_id}",
                category=LOG_CATEGORY_VENDOR,
            )
            if (
                "401" in error_message
                or "403" in error_message
                or "invalid_api_key" in error_message
            ):
                yield (
                    error_message.encode("utf-8"),
                    TTS2HttpResponseEventType.INVALID_KEY_ERROR,
                )
            else:
                yield (
                    error_message.encode("utf-8"),
                    TTS2HttpResponseEventType.ERROR,
                )

    async def clean(self) -> None:
        """Close the underlying httpx AsyncClient."""
        self.ten_env.log_debug("SperoTTS: clean() called.")
        if self.client:
            await self.client.aclose()

    def get_extra_metadata(self) -> dict[str, Any]:
        """Return extra metadata for TTFB metrics."""
        return {
            "model": self.config.params.get("model", ""),
            "voice": self.config.params.get("voice", ""),
        }
