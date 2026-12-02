#
# This file is part of TEN Framework, an open source project.
# Licensed under the Apache License, Version 2.0.
# See the LICENSE file for more information.
#
from ten_ai_base.tts2_http import (
    AsyncTTS2HttpClient,
    AsyncTTS2HttpConfig,
    AsyncTTS2HttpExtension,
)
from ten_ai_base.const import LOG_CATEGORY_KEY_POINT
from ten_ai_base.message import TTSAudioEndReason
from ten_ai_base.struct import TTSTextInput, TTSTextResult, TTSWord
from ten_runtime import AsyncTenEnv

from .config import TypecastTTSConfig
from .typecast_tts import TYPECAST_STREAM_SAMPLE_RATE, TypecastTTSClient


def _turn_seq_id(t: TTSTextInput) -> int | None:
    """The sequence ID the caller gave this segment, if it gave one."""
    seq_id = (t.metadata or {}).get("turn_seq_id")
    if isinstance(seq_id, int) and not isinstance(seq_id, bool):
        return seq_id
    return None


class TypecastTTSExtension(AsyncTTS2HttpExtension):
    """Typecast TTS extension using Typecast streaming TTS."""

    def __init__(self, name: str) -> None:
        super().__init__(name)
        self.config: TypecastTTSConfig = None
        self.client: TypecastTTSClient = None
        # Word timestamp state for the request whose text results are sent.
        self._words_request_id: str | None = None
        self._words_turn_seq_id = 0
        self._words_last_end_ms: int | None = None
        self._words_segment_end = False
        # The caller's sequence ID for the segment being synthesized, if any.
        self._words_segment_seq_id: int | None = None
        # PCM bytes already sent for the request whose audio is playing.
        self._audio_clock_bytes = 0

    async def create_config(self, config_json_str: str) -> AsyncTTS2HttpConfig:
        return TypecastTTSConfig.model_validate_json(config_json_str)

    async def create_client(
        self, config: AsyncTTS2HttpConfig, ten_env: AsyncTenEnv
    ) -> AsyncTTS2HttpClient:
        return TypecastTTSClient(
            config=config, ten_env=ten_env, on_words=self._send_words_result
        )

    async def request_tts(self, t: TTSTextInput) -> None:
        if self.config is not None and self.config.enable_words:
            self._words_segment_end = t.text_input_end
            self._words_segment_seq_id = _turn_seq_id(t)
            accepted = not (
                t.request_id == self.current_request_id
                and self.current_request_finished
            )
            if accepted and not t.text.strip():
                # No audio follows. Every segment still gets its result, so
                # the caller's sequence has no gap and the last one closes the
                # turn's transcript.
                await self._send_words_result(t.request_id, [])
        await super().request_tts(t)

    async def _send_words_result(
        self, request_id: str, words: list[TTSWord]
    ) -> None:
        if request_id != self._words_request_id:
            self._words_request_id = request_id
            self._words_turn_seq_id = 0
            self._words_last_end_ms = None

        result_words: list[TTSWord] = []
        for word in words:
            if result_words or self._words_last_end_ms is not None:
                prev_end = (
                    result_words[-1].start_ms + result_words[-1].duration_ms
                    if result_words
                    else self._words_last_end_ms
                )
                result_words.append(
                    TTSWord(word=" ", start_ms=prev_end, duration_ms=0)
                )
            result_words.append(word)

        if result_words:
            start_ms = result_words[0].start_ms
            last = result_words[-1]
            duration_ms = last.start_ms + last.duration_ms - start_ms
            self._words_last_end_ms = last.start_ms + last.duration_ms
        else:
            start_ms = self._words_last_end_ms or 0
            duration_ms = 0

        text_result_end = self._words_segment_end
        metadata = dict(self.metadatas.get(request_id) or {})
        # The caller numbers a turn's segments, including any it does not
        # send to TTS; echo that number so its captions stay in order.
        # Without one, segments are numbered here, in order.
        turn_seq_id = self._words_segment_seq_id
        if turn_seq_id is None:
            turn_seq_id = self._words_turn_seq_id
        metadata["turn_seq_id"] = turn_seq_id
        metadata["turn_status"] = int(text_result_end)
        self._words_turn_seq_id = turn_seq_id + 1

        self.ten_env.log_info(
            f"TypecastTTS: sending text result with {len(words)} words, "
            f"text_result_end: {text_result_end} for request_id: {request_id}",
            category=LOG_CATEGORY_KEY_POINT,
        )
        await self.send_tts_text_result(
            TTSTextResult(
                request_id=request_id,
                text="".join(word.word for word in result_words),
                start_ms=start_ms,
                duration_ms=duration_ms,
                words=result_words,
                text_result_end=text_result_end,
                metadata=metadata,
            )
        )

    async def send_tts_audio_start(
        self,
        request_id: str,
        turn_id: int = -1,
        extra_metadata: dict | None = None,
    ) -> None:
        self._audio_clock_bytes = 0
        await super().send_tts_audio_start(
            request_id, turn_id=turn_id, extra_metadata=extra_metadata
        )

    async def send_tts_audio_data(
        self, audio_data: bytes, timestamp: int = 0
    ) -> None:
        if self.config is not None and self.config.enable_words:
            # Stamp frames with the request's PCM clock, the timeline the
            # word timestamps use: 0 is the request's first audio.
            bytes_per_second = (
                self.synthesize_audio_sample_rate()
                * self.synthesize_audio_sample_width()
                * self.synthesize_audio_channels()
            )
            timestamp = self._audio_clock_bytes * 1000 // bytes_per_second
            self._audio_clock_bytes += len(audio_data)
        await super().send_tts_audio_data(audio_data, timestamp)

    def vendor(self) -> str:
        return "typecast"

    def synthesize_audio_sample_rate(self) -> int:
        return TYPECAST_STREAM_SAMPLE_RATE

    async def _send_audio_end_and_finish(
        self,
        request_id: str,
        reason: TTSAudioEndReason,
        log_message: str | None = None,
    ) -> None:
        # The base PCMWriter may retain tail bytes while a write is in flight.
        # Its cleanup flush then writes those bytes on this second pass.
        recorder = self.recorder_map.get(request_id)
        if recorder:
            await recorder.flush()

        await super()._send_audio_end_and_finish(
            request_id=request_id,
            reason=reason,
            log_message=log_message,
        )
