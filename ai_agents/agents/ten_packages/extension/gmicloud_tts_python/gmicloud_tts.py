#
# This file is part of TEN Framework, an open source project.
# Licensed under the Apache License, Version 2.0.
# See the LICENSE file for more information.
#
"""GMI Cloud request-queue client for the TEN TTS extension."""

from __future__ import annotations

import array
import asyncio
import copy
import io
import ipaddress
import json
import math
import sys
import wave
from collections.abc import AsyncIterator
from typing import Any
from urllib.parse import quote, urlparse

import aiohttp
from ten_ai_base.const import LOG_CATEGORY_VENDOR
from ten_ai_base.struct import TTS2HttpResponseEventType
from ten_ai_base.tts2_http import AsyncTTS2HttpClient
from ten_runtime import AsyncTenEnv

from .config import RESERVED_PAYLOAD_KEYS, GmicloudTTSConfig

QUEUE_PATH = "/api/v1/ie/requestqueue/apikey/requests"
MAX_AUDIO_BYTES = 25 * 1024 * 1024
PCM_CHUNK_MS = 20
MAX_AUDIO_SECONDS = 600
MIN_SOURCE_RATE = 8000
MAX_SOURCE_RATE = 96000
MAX_CHANNELS = 8


class GmicloudTTSError(RuntimeError):
    """GMI Cloud TTS failure with the HTTP status when one was returned."""

    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


def model_family(model: str) -> str:
    """Return the GMI request family for a model id."""
    lowered = model.lower()
    if lowered.startswith("minimax-tts"):
        return "minimax"
    if lowered.startswith("chatterbox"):
        return "chatterbox"
    return "inworld"


def default_voice(model: str) -> str | None:
    """Return the family default voice, or None when a voice is required."""
    family = model_family(model)
    if family == "minimax":
        return "English_expressive_narrator"
    if family == "chatterbox":
        return None
    return "Dennis"


def build_payload(text: str, params: dict[str, Any]) -> dict[str, Any]:
    """Build one GMI request payload from validated TEN params."""
    model = str(params.get("model") or "inworld-tts-2")
    family = model_family(model)
    voice = params.get("voice") or default_voice(model)
    speed = float(params.get("speed", 1.0))

    if family == "minimax":
        payload: dict[str, Any] = {
            "text": text,
            "speed": speed,
            "format": "wav",
        }
        if voice:
            payload["voice_id"] = voice
    elif family == "chatterbox":
        if not voice:
            raise ValueError(
                "Chatterbox models require params.voice to contain a Resemble "
                "voice UUID"
            )
        payload = {
            "data": text,
            "voice_uuid": voice,
            "output_format": "wav",
        }
    else:
        payload = {
            "text": text,
            "audio_encoding": "WAV",
            "speaking_rate": speed,
        }
        if voice:
            payload["voice_id"] = voice
        if params.get("temperature") is not None:
            payload["temperature"] = params["temperature"]
        if params.get("timestamp_type") is not None:
            payload["timestamp_type"] = params["timestamp_type"]

    extra_payload = params.get("extra_payload") or {}
    if not isinstance(extra_payload, dict):
        raise ValueError("params.extra_payload must be an object")
    reserved = {str(key).strip().lower() for key in extra_payload}.intersection(
        RESERVED_PAYLOAD_KEYS
    )
    if reserved:
        raise ValueError(
            "params.extra_payload must not override reserved fields: "
            + ", ".join(sorted(reserved))
        )
    payload.update(copy.deepcopy(extra_payload))
    return payload


def extract_audio_url(data: dict[str, Any]) -> str | None:
    """Extract the first audio URL from a GMI queue response."""
    outcome = data.get("outcome")
    if not isinstance(outcome, dict):
        return None
    audio_url = outcome.get("audio_url")
    if isinstance(audio_url, str) and audio_url:
        return audio_url.strip()
    for key in ("media_urls", "medias", "media"):
        items = outcome.get(key)
        if not isinstance(items, list):
            continue
        for item in items:
            if isinstance(item, str) and item:
                return item.strip()
            if isinstance(item, dict):
                url = item.get("url")
                if isinstance(url, str) and url:
                    return url.strip()
    return None


def _decode_pcm16(raw: bytes, channels: int) -> array.array:
    samples = array.array("h")
    samples.frombytes(raw[: len(raw) - (len(raw) % 2)])
    if sys.byteorder == "big":
        samples.byteswap()
    if channels == 1:
        return samples
    mono = array.array("h")
    usable = len(samples) - (len(samples) % channels)
    for index in range(0, usable, channels):
        mono.append(round(sum(samples[index : index + channels]) / channels))
    return mono


def _resample(
    samples: array.array, source_rate: int, target_rate: int
) -> bytes:
    if source_rate == target_rate:
        return samples.tobytes()
    if not samples:
        return b""
    output_count = max(1, round(len(samples) * target_rate / source_rate))
    output = array.array("h")
    scale = source_rate / target_rate
    for index in range(output_count):
        position = index * scale
        lower = min(int(math.floor(position)), len(samples) - 1)
        upper = min(lower + 1, len(samples) - 1)
        fraction = position - lower
        value = samples[lower] * (1.0 - fraction) + samples[upper] * fraction
        output.append(max(-32768, min(32767, round(value))))
    return output.tobytes()


def wav_to_pcm16_mono(wav_bytes: bytes, target_rate: int) -> bytes:
    """Decode WAV audio to mono signed 16-bit PCM at target_rate."""
    try:
        with wave.open(io.BytesIO(wav_bytes), "rb") as wav_file:
            channels = wav_file.getnchannels()
            sample_width = wav_file.getsampwidth()
            source_rate = wav_file.getframerate()
            frame_count = wav_file.getnframes()
            if (
                not MIN_SOURCE_RATE <= source_rate <= MAX_SOURCE_RATE
                or not 1 <= channels <= MAX_CHANNELS
                or frame_count > source_rate * MAX_AUDIO_SECONDS
            ):
                raise GmicloudTTSError(
                    "GMI Cloud returned WAV audio outside supported bounds"
                )
            frames = wav_file.readframes(frame_count)
    except (EOFError, wave.Error) as error:
        raise GmicloudTTSError(
            f"GMI Cloud returned malformed WAV audio: {error}"
        ) from error
    if channels < 1 or source_rate < 1:
        raise GmicloudTTSError(
            "GMI Cloud returned WAV audio with invalid channel or rate data"
        )
    if sample_width == 1:
        samples = array.array("h", [(value - 128) * 256 for value in frames])
        if channels > 1:
            samples = _decode_pcm16(samples.tobytes(), channels)
    elif sample_width == 2:
        samples = _decode_pcm16(frames, channels)
    elif sample_width == 3:
        values = []
        for index in range(0, len(frames) - 2, 3):
            values.append(
                int.from_bytes(frames[index : index + 3], "little", signed=True)
                >> 8
            )
        samples = array.array("h", values)
        if channels > 1:
            samples = _decode_pcm16(samples.tobytes(), channels)
    elif sample_width == 4:
        values = array.array("i")
        values.frombytes(frames[: len(frames) - (len(frames) % 4)])
        if sys.byteorder == "big":
            values.byteswap()
        samples = array.array(
            "h", [max(-32768, min(32767, value >> 16)) for value in values]
        )
        if channels > 1:
            samples = _decode_pcm16(samples.tobytes(), channels)
    else:
        raise GmicloudTTSError(
            "GMI Cloud returned unsupported WAV sample width: "
            f"{sample_width} bytes"
        )
    if not samples:
        raise GmicloudTTSError("GMI Cloud returned WAV audio with no samples")
    return _resample(samples, source_rate, target_rate)


def pcm_chunks(pcm: bytes, sample_rate: int) -> list[bytes]:
    """Split PCM into 20 ms chunks without splitting a 16-bit sample."""
    chunk_size = max(2, int(sample_rate * PCM_CHUNK_MS / 1000) * 2)
    return [
        pcm[index : index + chunk_size]
        for index in range(0, len(pcm), chunk_size)
    ]


class GmicloudTTSClient(AsyncTTS2HttpClient):
    """TEN HTTP TTS client backed by GMI Cloud's request queue."""

    def __init__(
        self,
        config: GmicloudTTSConfig,
        ten_env: AsyncTenEnv,
        session: aiohttp.ClientSession | None = None,
    ) -> None:
        super().__init__()
        self.config = config
        self.ten_env = ten_env
        self._session = session
        self._owns_session = session is None
        self._cancelled = False
        self._active_task: asyncio.Task[Any] | None = None

    async def cancel(self) -> None:
        """Cancel the active queue request, poll, or audio download."""
        self._cancelled = True
        task = self._active_task
        if task is not None and not task.done():
            task.cancel()

    async def clean(self) -> None:
        """Close the HTTP session created by this client."""
        await self.cancel()
        if self._active_task is not None:
            try:
                await self._active_task
            except (asyncio.CancelledError, Exception):
                pass
            self._active_task = None
        if self._owns_session and self._session is not None:
            await self._session.close()
            self._session = None

    def get_extra_metadata(self) -> dict[str, Any]:
        """Return model and voice metadata for TEN TTFB metrics."""
        params = self.config.params
        model = str(params.get("model") or "inworld-tts-2")
        return {
            "model": model,
            "voice": str(params.get("voice") or default_voice(model) or ""),
        }

    async def get(
        self, text: str, request_id: str
    ) -> AsyncIterator[tuple[bytes | None, TTS2HttpResponseEventType]]:
        """Synthesize one text input and yield TEN PCM response events."""
        if self._active_task is not None and not self._active_task.done():
            yield (
                b"GMI Cloud TTS already has an active synthesis request",
                TTS2HttpResponseEventType.ERROR,
            )
            return
        self._cancelled = False
        if not isinstance(text, str) or not text.strip():
            yield None, TTS2HttpResponseEventType.END
            return

        task = asyncio.create_task(self._synthesize(text))
        self._active_task = task
        try:
            pcm = await task
        except asyncio.CancelledError:
            if not self._cancelled:
                raise
            yield None, TTS2HttpResponseEventType.FLUSH
            return
        except GmicloudTTSError as error:
            self.ten_env.log_error(
                f"GMI Cloud TTS error for request_id {request_id}: {error}",
                category=LOG_CATEGORY_VENDOR,
            )
            event = (
                TTS2HttpResponseEventType.INVALID_KEY_ERROR
                if error.status in (401, 403)
                else TTS2HttpResponseEventType.ERROR
            )
            yield str(error).encode("utf-8"), event
            return
        except Exception as error:  # TEN requires one terminal error event.
            message = f"GMI Cloud TTS error: {error}"
            self.ten_env.log_error(
                f"{message} for request_id {request_id}",
                category=LOG_CATEGORY_VENDOR,
            )
            yield message.encode("utf-8"), TTS2HttpResponseEventType.ERROR
            return
        finally:
            if self._active_task is task:
                self._active_task = None

        sample_rate = int(self.config.params.get("sample_rate", 48000))
        for chunk in pcm_chunks(pcm, sample_rate):
            if self._cancelled:
                yield None, TTS2HttpResponseEventType.FLUSH
                return
            yield chunk, TTS2HttpResponseEventType.RESPONSE
        yield None, TTS2HttpResponseEventType.END

    async def _get_session(self) -> aiohttp.ClientSession:
        if self._session is None:
            timeout = aiohttp.ClientTimeout(
                total=float(self.config.params.get("timeout_secs", 60.0))
            )
            self._session = aiohttp.ClientSession(
                timeout=timeout, trust_env=True
            )
        return self._session

    async def _synthesize(self, text: str) -> bytes:
        params = self.config.params
        base_url = str(
            params.get("base_url") or "https://console.gmicloud.ai"
        ).rstrip("/")
        headers = {
            "Authorization": f"Bearer {params['api_key']}",
            "Content-Type": "application/json",
        }
        body = {
            "model": str(params.get("model") or "inworld-tts-2"),
            "payload": build_payload(text, params),
        }
        session = await self._get_session()
        async with session.post(
            f"{base_url}{QUEUE_PATH}",
            json=body,
            headers=headers,
            allow_redirects=False,
        ) as response:
            data = await self._read_json(
                response, "synthesis request", str(params.get("api_key") or "")
            )
        data, audio_url = await self._resolve_result(
            session, base_url, headers, data
        )
        status = str(data.get("status") or "").lower()
        if not audio_url or status in ("failed", "cancelled", "error"):
            raise GmicloudTTSError(
                "GMI Cloud TTS failed: "
                f"status={data.get('status')!r}, "
                f"request_id={data.get('request_id')!r}"
            )
        wav_bytes = await self._download_audio(session, audio_url)
        return await asyncio.to_thread(
            wav_to_pcm16_mono,
            wav_bytes,
            int(params.get("sample_rate", 48000)),
        )

    async def _resolve_result(
        self,
        session: aiohttp.ClientSession,
        base_url: str,
        headers: dict[str, str],
        data: dict[str, Any],
    ) -> tuple[dict[str, Any], str | None]:
        audio_url = extract_audio_url(data)
        request_id = data.get("request_id")
        status = str(data.get("status") or "").lower()
        if (
            audio_url
            or status in ("failed", "cancelled", "error")
            or not request_id
        ):
            return data, audio_url

        attempts = int(self.config.params.get("poll_attempts", 90))
        interval = float(self.config.params.get("poll_interval_secs", 2.0))
        last_error: GmicloudTTSError | None = None
        deadline = (
            asyncio.get_running_loop().time()
            + attempts * interval
            + float(self.config.params.get("timeout_secs", 60.0))
        )
        for _ in range(attempts):
            if asyncio.get_running_loop().time() > deadline:
                raise GmicloudTTSError("GMI Cloud TTS queue polling timed out")
            await asyncio.sleep(interval)
            if self._cancelled:
                raise asyncio.CancelledError
            try:
                async with session.get(
                    f"{base_url}{QUEUE_PATH}/{quote(str(request_id), safe='')}",
                    headers=headers,
                    allow_redirects=False,
                ) as response:
                    data = await self._read_json(
                        response,
                        "status poll",
                        str(self.config.params.get("api_key") or ""),
                    )
            except GmicloudTTSError as error:
                if error.status in (401, 403, 404, 402):
                    raise
                last_error = error
                continue
            except (aiohttp.ClientError, TimeoutError) as error:
                last_error = GmicloudTTSError(
                    f"GMI Cloud status poll network error: {error}"
                )
                continue
            audio_url = extract_audio_url(data)
            status = str(data.get("status") or "").lower()
            if audio_url or status in ("failed", "cancelled", "error"):
                return data, audio_url
        if last_error is not None:
            raise last_error
        return data, audio_url

    async def _download_audio(
        self, session: aiohttp.ClientSession, audio_url: str
    ) -> bytes:
        parsed = urlparse(audio_url)
        host = (parsed.hostname or "").lower()
        blocked = host in ("localhost",) or host.endswith(".local")
        try:
            address = ipaddress.ip_address(host)
            blocked = blocked or not address.is_global
        except ValueError:
            pass
        if (
            parsed.scheme != "https"
            or not parsed.netloc
            or parsed.username
            or parsed.password
            or blocked
        ):
            raise GmicloudTTSError("GMI Cloud returned an invalid audio URL")
        async with session.get(audio_url, allow_redirects=False) as response:
            if response.status != 200:
                error_text = self._safe_error_text(
                    (await self._read_bounded(response, 65536)).decode(
                        "utf-8", "replace"
                    ),
                    str(self.config.params.get("api_key") or ""),
                )
                raise GmicloudTTSError(
                    f"GMI Cloud audio download error: HTTP {response.status} - "
                    f"{error_text}",
                    status=response.status,
                )
            declared = response.content_length
            if declared is not None and declared > MAX_AUDIO_BYTES:
                raise GmicloudTTSError(
                    "GMI Cloud audio exceeds the 25 MiB download limit"
                )
            chunks: list[bytes] = []
            total = 0
            async for chunk in response.content.iter_chunked(65536):
                total += len(chunk)
                if total > MAX_AUDIO_BYTES:
                    raise GmicloudTTSError(
                        "GMI Cloud audio exceeds the 25 MiB download limit"
                    )
                chunks.append(chunk)
        return b"".join(chunks)

    @staticmethod
    async def _read_bounded(
        response: aiohttp.ClientResponse, limit: int
    ) -> bytes:
        chunks: list[bytes] = []
        total = 0
        async for chunk in response.content.iter_chunked(65536):
            total += len(chunk)
            if total > limit:
                raise GmicloudTTSError(
                    "GMI Cloud response exceeds the size limit"
                )
            chunks.append(chunk)
        return b"".join(chunks)

    @staticmethod
    def _safe_error_text(text: str, secret: str) -> str:
        safe = text.replace(secret, "***") if secret else text
        return safe[:500]

    @classmethod
    async def _read_json(
        cls, response: aiohttp.ClientResponse, operation: str, secret: str = ""
    ) -> dict[str, Any]:
        if not 200 <= response.status < 300:
            error_text = cls._safe_error_text(
                (await cls._read_bounded(response, 65536)).decode(
                    "utf-8", "replace"
                ),
                secret,
            )
            raise GmicloudTTSError(
                f"GMI Cloud {operation} error: "
                f"HTTP {response.status} - {error_text}",
                status=response.status,
            )
        try:
            raw = await cls._read_bounded(response, 1024 * 1024)
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as error:
            raise GmicloudTTSError(
                f"GMI Cloud {operation} returned malformed JSON"
            ) from error
        if not isinstance(data, dict):
            raise GmicloudTTSError(
                f"GMI Cloud {operation} returned a non-object JSON body"
            )
        return data
