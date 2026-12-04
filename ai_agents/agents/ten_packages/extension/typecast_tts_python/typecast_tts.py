#
# This file is part of TEN Framework, an open source project.
# Licensed under the Apache License, Version 2.0.
# See the LICENSE file for more information.
#
import asyncio
import audioop  # pylint: disable=deprecated-module
import io
import wave
from time import monotonic_ns
from typing import (
    Any,
    AsyncGenerator,
    AsyncIterator,
    Awaitable,
    Callable,
    Tuple,
)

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


# Fixed descriptions of Typecast HTTP statuses. The SDK's own message quotes
# the response body, which can echo the request text, so it is never sent.
_STATUS_REASONS = {
    400: "bad request",
    401: "unauthorized",
    402: "payment required",
    403: "forbidden",
    404: "not found",
    422: "unprocessable request",
    429: "rate limited",
}


def vendor_error_message(error: Exception) -> str:
    """A description of a failed request that never quotes the response."""
    if not isinstance(error, TypecastError):
        # A response that fails validation or decoding can be quoted in the
        # exception, so only its type goes out.
        return f"Typecast response could not be read ({type(error).__name__})"
    status = getattr(error, "status_code", None)
    if not isinstance(status, int):
        return f"Typecast API error ({type(error).__name__})"
    if status in _STATUS_REASONS:
        reason = _STATUS_REASONS[status]
    elif 500 <= status < 600:
        reason = "server error"
    else:
        reason = "request failed"
    return f"Typecast API error: HTTP {status} {reason}"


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
        self.ttfb_ms: int | None = None
        # The timestamps request in flight, cancelled by a flush so that the
        # serial TTS queue is released at once rather than when it returns.
        self._timestamps_request: asyncio.Future | None = None
        self._client: AsyncTypecast | None = None
        self._stream: AsyncGenerator[bytes, None] | None = None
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
            self._client.session.headers["User-Agent"] += " ten-framework"
        return self._client

    async def cancel(self):
        self.ten_env.log_debug("TypecastTTS: cancel() called.")
        self._is_cancelled = True
        if self._timestamps_request is not None:
            self._timestamps_request.cancel()

    def get(  # pylint: disable=invalid-overridden-method
        self, text: str, request_id: str
    ) -> AsyncIterator[Tuple[bytes | None, TTS2HttpResponseEventType]]:
        """Start timing at the call, before the async iterator is consumed."""
        self.ttfb_ms = None
        started = monotonic_ns()

        async def measured():
            async for audio, event in self._get(text, request_id):
                if (
                    event == TTS2HttpResponseEventType.RESPONSE
                    and audio
                    and self.ttfb_ms is None
                ):
                    self.ttfb_ms = (monotonic_ns() - started) // 1_000_000
                yield audio, event

        return measured()

    async def _get(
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

            self._stream = client.text_to_speech_stream(
                request, chunk_size=self.config.chunk_size
            )
            async for chunk in self._stream:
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
                converter.finish()
                self.ten_env.log_debug(
                    f"TypecastTTS: sending END event for request_id: {request_id}"
                )
                yield None, TTS2HttpResponseEventType.END

        except Exception as e:  # pylint: disable=broad-exception-caught
            error_message = vendor_error_message(e)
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

    async def close_stream(self):
        stream, self._stream = self._stream, None
        if stream is not None:
            await stream.aclose()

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
        response = await self._request_timestamps(client, request)

        if response is None or self._is_cancelled:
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

    async def _request_timestamps(
        self, client: AsyncTypecast, request: TTSRequestWithTimestamps
    ) -> Any:
        """The timestamps response, or None if a flush cancelled the request."""
        if self._is_cancelled:
            return None
        task = asyncio.ensure_future(
            client.text_to_speech_with_timestamps(request, granularity="word")
        )
        self._timestamps_request = task
        try:
            # wait() does not raise when the task is cancelled by cancel(),
            # but does when this request is itself cancelled.
            await asyncio.wait({task})
        finally:
            self._timestamps_request = None
            if not task.done():
                task.cancel()
        if task.cancelled():
            return None
        if self._is_cancelled:
            # Completed as the flush arrived; mark any error as retrieved.
            task.exception()
            return None
        return task.result()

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
