#
# This file is part of TEN Framework, an open source project.
# Licensed under the Apache License, Version 2.0.
# See the LICENSE file for more information.
#
import audioop  # pylint: disable=deprecated-module
import io
import wave
from typing import Any, AsyncIterator, Awaitable, Callable, Tuple

from ten_ai_base.const import LOG_CATEGORY_VENDOR
from ten_ai_base.struct import TTS2HttpResponseEventType, TTSWord
from ten_ai_base.tts2_http import AsyncTTS2HttpClient
from ten_runtime import AsyncTenEnv
from typecast import AsyncTypecast, TypecastError
from typecast.models import TTSRequestStream, TTSRequestWithTimestamps

from .config import TypecastTTSConfig
from .pcm import BYTES_PER_SAMPLE, NUMBER_OF_CHANNELS, StreamingWavToPcm16

TYPECAST_STREAM_SAMPLE_RATE = 32000

# Called with (request_id, words) before a segment's audio is yielded. Word
# times are on the request's audio timeline: 0 is the request's first audio.
WordsCallback = Callable[[str, list[TTSWord]], Awaitable[None]]


def wav_to_pcm(audio: bytes) -> bytes:
    """PCM16 mono at the stream's rate, from a complete WAV file.

    The timestamps endpoint returns 44.1 kHz while the stream is 32 kHz, so
    the file's own format is read and converted; extra header chunks are
    handled. Audio that is not 16-bit is refused rather than played wrongly.
    """
    with wave.open(io.BytesIO(audio)) as wav:
        rate = wav.getframerate()
        channels = wav.getnchannels()
        width = wav.getsampwidth()
        pcm = wav.readframes(wav.getnframes())
    if width != BYTES_PER_SAMPLE or channels not in (1, 2):
        raise ValueError(
            f"unexpected Typecast audio: {channels} channel(s), {width * 8}-bit"
        )
    if channels == 2:
        pcm = audioop.tomono(pcm, BYTES_PER_SAMPLE, 0.5, 0.5)
    if rate != TYPECAST_STREAM_SAMPLE_RATE:
        pcm, _ = audioop.ratecv(
            pcm,
            BYTES_PER_SAMPLE,
            NUMBER_OF_CHANNELS,
            rate,
            TYPECAST_STREAM_SAMPLE_RATE,
            None,
        )
    return pcm


def pcm_duration_ms(pcm_bytes: int) -> float:
    """Exact duration of PCM at the stream's format, in (fractional) ms."""
    bytes_per_second = (
        TYPECAST_STREAM_SAMPLE_RATE * BYTES_PER_SAMPLE * NUMBER_OF_CHANNELS
    )
    return pcm_bytes * 1000 / bytes_per_second


class TypecastTTSClient(AsyncTTS2HttpClient):
    """Typecast TTS client backed by the official Typecast Python SDK."""

    def __init__(
        self,
        config: TypecastTTSConfig,
        ten_env: AsyncTenEnv,
        on_words: WordsCallback | None = None,
    ):
        super().__init__()
        self.config = config
        self.ten_env = ten_env
        self._is_cancelled = False
        self._client: AsyncTypecast | None = None
        self._on_words = on_words
        # PCM bytes already produced for the current request. Word times of
        # later segments of the same request are offset by their duration,
        # converted once from the byte total so rounding cannot accumulate.
        self._words_request_id: str | None = None
        self._words_audio_bytes = 0

        ten_env.log_info(f"TypecastTTS initialized with URL: {self.config.url}")

    async def _ensure_client(self) -> AsyncTypecast:
        if self._client is None:
            self._client = AsyncTypecast(
                host=self.config.url,
                api_key=self.config.params["api_key"],
            )
            await self._client.__aenter__()
        return self._client

    async def cancel(self):
        self.ten_env.log_debug("TypecastTTS: cancel() called.")
        self._is_cancelled = True

    async def get(
        self, text: str, request_id: str
    ) -> AsyncIterator[Tuple[bytes | None, TTS2HttpResponseEventType]]:
        self._is_cancelled = False

        if len(text.strip()) == 0:
            self.ten_env.log_warn(
                f"TypecastTTS: empty text for request_id: {request_id}.",
                category=LOG_CATEGORY_VENDOR,
            )
            yield None, TTS2HttpResponseEventType.END
            return

        try:
            payload = {**self.config.params}
            payload.pop("api_key", None)

            output = dict(payload.get("output") or {})
            output["audio_format"] = "wav"
            payload["output"] = output
            payload["text"] = text

            if self.config.enable_words:
                async for event in self._get_with_timestamps(
                    payload, request_id
                ):
                    yield event
                return

            request = TTSRequestStream.model_validate(payload)
            converter = StreamingWavToPcm16()
            client = await self._ensure_client()

            self.ten_env.log_debug(
                f"TypecastTTS: sending request for request_id: {request_id}"
            )

            async for chunk in client.text_to_speech_stream(
                request, chunk_size=self.config.chunk_size
            ):
                if self._is_cancelled:
                    self.ten_env.log_debug(
                        f"Cancellation detected, flushing TTS stream for request_id: {request_id}"
                    )
                    yield None, TTS2HttpResponseEventType.FLUSH
                    return

                pcm = converter.feed(chunk)
                if pcm:
                    yield pcm, TTS2HttpResponseEventType.RESPONSE

            if not self._is_cancelled:
                self.ten_env.log_debug(
                    f"TypecastTTS: sending END event for request_id: {request_id}"
                )
                yield None, TTS2HttpResponseEventType.END

        except Exception as e:  # pylint: disable=broad-exception-caught
            # A Typecast API error carries the vendor's own message. Anything
            # else (a response that fails validation, a decode error) can quote
            # the response, which holds the spoken text, so only its type goes
            # out.
            error_message = (
                str(e)
                if isinstance(e, TypecastError)
                else f"Typecast response could not be read ({type(e).__name__})"
            )
            self.ten_env.log_error(
                f"vendor_error: {error_message} for request_id: {request_id}",
                category=LOG_CATEGORY_VENDOR,
            )
            event = (
                TTS2HttpResponseEventType.INVALID_KEY_ERROR
                if isinstance(e, TypecastError)
                and getattr(e, "status_code", None) in (401, 403)
                else TTS2HttpResponseEventType.ERROR
            )
            yield error_message.encode("utf-8"), event

    async def _get_with_timestamps(
        self, payload: dict[str, Any], request_id: str
    ) -> AsyncIterator[Tuple[bytes | None, TTS2HttpResponseEventType]]:
        """Synthesize one segment with word timestamps (non-streaming)."""
        if request_id != self._words_request_id:
            self._words_request_id = request_id
            self._words_audio_bytes = 0

        request = TTSRequestWithTimestamps.model_validate(payload)
        client = await self._ensure_client()

        self.ten_env.log_debug(
            f"TypecastTTS: sending timestamps request for request_id: {request_id}"
        )
        response = await client.text_to_speech_with_timestamps(
            request, granularity="word"
        )

        if self._is_cancelled:
            self.ten_env.log_debug(
                f"Cancellation detected, dropping TTS audio for request_id: {request_id}"
            )
            yield None, TTS2HttpResponseEventType.FLUSH
            return

        if response.audio_format != "wav":
            raise ValueError(
                f"unexpected Typecast audio_format: {response.audio_format}"
            )

        pcm = wav_to_pcm(response.audio_bytes)
        offset_ms = pcm_duration_ms(self._words_audio_bytes)
        self._words_audio_bytes += len(pcm)

        words = []
        for word in response.words or []:
            start_ms = round(offset_ms + word.start * 1000)
            end_ms = round(offset_ms + word.end * 1000)
            words.append(
                TTSWord(
                    word=word.text,
                    start_ms=start_ms,
                    duration_ms=end_ms - start_ms,
                )
            )
        self.ten_env.log_info(
            f"TypecastTTS: received {len(words)} words, "
            f"{int(pcm_duration_ms(len(pcm)))}ms audio for request_id: "
            f"{request_id}",
            category=LOG_CATEGORY_VENDOR,
        )
        if self._on_words is not None:
            await self._on_words(request_id, words)

        chunk_size = self.config.chunk_size
        chunk_size -= chunk_size % (BYTES_PER_SAMPLE * NUMBER_OF_CHANNELS)
        chunk_size = max(chunk_size, BYTES_PER_SAMPLE * NUMBER_OF_CHANNELS)
        for start in range(0, len(pcm), chunk_size):
            if self._is_cancelled:
                self.ten_env.log_debug(
                    f"Cancellation detected, flushing TTS audio for request_id: {request_id}"
                )
                yield None, TTS2HttpResponseEventType.FLUSH
                return
            yield pcm[start : start + chunk_size], (
                TTS2HttpResponseEventType.RESPONSE
            )

        if not self._is_cancelled:
            self.ten_env.log_debug(
                f"TypecastTTS: sending END event for request_id: {request_id}"
            )
            yield None, TTS2HttpResponseEventType.END

    async def clean(self):
        self.ten_env.log_debug("TypecastTTS: clean() called.")
        if self._client is not None:
            await self._client.__aexit__(None, None, None)
            self._client = None

    def get_extra_metadata(self) -> dict[str, Any]:
        return {
            "vendor": "typecast",
            "model": self.config.params.get("model", ""),
            "voice_id": self.config.params.get("voice_id", ""),
        }
