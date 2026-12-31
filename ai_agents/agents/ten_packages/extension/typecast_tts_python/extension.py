#
# This file is part of TEN Framework, an open source project.
# Licensed under the Apache License, Version 2.0.
# See the LICENSE file for more information.
#
import asyncio
import os
import time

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


def _wall_clock_ms() -> int:
    """Now, in Unix epoch milliseconds."""
    return int(time.time() * 1000)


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
        self._emitted_audio_bytes = 0
        self._dump_start_offset = 0
        self._finish_task: asyncio.Task | None = None
        self._terminal_audio_sent = False
        # Word timestamp state for the request whose text results are sent.
        self._words_request_id: str | None = None
        self._words_turn_seq_id = 0
        self._words_last_end_ms: int | None = None
        self._words_segment_end = False
        # The caller's sequence ID for the segment being synthesized, if any.
        self._words_segment_seq_id: int | None = None
        # PCM bytes already sent for the request whose audio is playing.
        self._audio_clock_bytes = 0
        # (request_id, epoch ms) that request's word and frame times count
        # from, so they are wall-clock times as other TTS extensions send.
        self._clock_base: tuple[str, int] | None = None

    async def create_config(self, config_json_str: str) -> AsyncTTS2HttpConfig:
        return TypecastTTSConfig.model_validate_json(config_json_str)

    async def create_client(
        self, config: AsyncTTS2HttpConfig, ten_env: AsyncTenEnv
    ) -> AsyncTTS2HttpClient:
        return TypecastTTSClient(
            config=config, ten_env=ten_env, on_words=self._send_words_result
        )

    def _request_clock_base_ms(self, request_id: str | None) -> int:
        """The wall-clock time a request's audio timeline starts at.

        Taken once per request, when its first words or audio arrive; word
        and frame times are this plus their offset in the request's audio.
        """
        key = request_id or ""
        if self._clock_base is None or self._clock_base[0] != key:
            self._clock_base = (key, _wall_clock_ms())
        return self._clock_base[1]

    async def _send_words_result(
        self, request_id: str, words: list[TTSWord]
    ) -> None:
        if request_id != self._words_request_id:
            self._words_request_id = request_id
            self._words_turn_seq_id = 0
            self._words_last_end_ms = None
        base_ms = self._request_clock_base_ms(request_id)
        words = [
            TTSWord(
                word=word.word,
                start_ms=base_ms + word.start_ms,
                duration_ms=word.duration_ms,
            )
            for word in words
        ]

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
            start_ms = self._words_last_end_ms or base_ms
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

    def vendor(self) -> str:
        return "typecast"

    def synthesize_audio_sample_rate(self) -> int:
        return TYPECAST_STREAM_SAMPLE_RATE

    async def send_tts_ttfb_metrics(
        self,
        request_id: str,
        ttfb_ms: int,
        turn_id: int = -1,
        extra_metadata: dict | None = None,
    ) -> None:
        if self.client and self.client.ttfb_ms is not None:
            ttfb_ms = self.client.ttfb_ms
        await super().send_tts_ttfb_metrics(
            request_id, ttfb_ms, turn_id, extra_metadata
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

        if t.request_id != self.current_request_id:
            # A flush may cancel the child before the HTTP base initializes it.
            # The previous request's audio start must not survive this boundary.
            self.request_ts = None
            self._emitted_audio_bytes = 0
            self._finish_task = None
            self._terminal_audio_sent = False
            self._dump_start_offset = 0
        # Let the inherited flush path cancel the HTTP wait, not the queue loop.
        task = asyncio.create_task(super().request_tts(t))
        self.current_task = task
        try:
            await task
        finally:
            if self.client:
                await self.client.close_stream()
            if self.current_task is task:
                self.current_task = None

    async def send_tts_audio_start(
        self,
        request_id: str,
        turn_id: int = -1,
        extra_metadata: dict | None = None,
    ) -> None:
        # Keep the HTTP base timestamp visible while the start send is pending:
        # the flush path signals child cancellation without waiting for it.
        self._audio_clock_bytes = 0
        start_ts = self.request_ts
        try:
            recorder = self.recorder_map.get(request_id)
            if recorder:
                # Capture the append offset before the first write, inside the
                # inherited request error handler so a stat failure can finalize.
                try:
                    self._dump_start_offset = os.path.getsize(
                        recorder.file_name
                    )
                except FileNotFoundError:
                    self._dump_start_offset = 0
            await super().send_tts_audio_start(
                request_id, turn_id, extra_metadata
            )
        finally:
            # Preserve timing even when the pending start send is cancelled.
            self.request_ts = start_ts

    async def send_tts_audio_data(
        self, audio_data: bytes, timestamp: int = 0
    ) -> None:
        if self.config is not None and self.config.enable_words:
            bytes_per_second = (
                self.synthesize_audio_sample_rate()
                * self.synthesize_audio_sample_width()
                * self.synthesize_audio_channels()
            )
            timestamp = self._request_clock_base_ms(self.current_request_id) + (
                self._audio_clock_bytes * 1000 // bytes_per_second
            )
        await super().send_tts_audio_data(audio_data, timestamp)
        self._audio_clock_bytes += len(audio_data)
        self._emitted_audio_bytes += len(audio_data)

    async def cancel_tts(self) -> None:
        if self._finish_task is not None:
            # Finish the winning terminal event before acknowledging a flush.
            await self._send_audio_end_and_finish(
                self.current_request_id, TTSAudioEndReason.INTERRUPTED
            )
            return
        # Received bytes can include a frame cancelled before its send completed.
        self.total_audio_bytes = self._emitted_audio_bytes
        await super().cancel_tts()

    async def _send_audio_end_and_finish(
        self,
        request_id: str,
        reason: TTSAudioEndReason,
        log_message: str | None = None,
    ) -> None:
        if self._finish_task is None or (
            self._finish_task.done()
            and self._finish_task.exception() is not None
        ):
            self._finish_task = asyncio.create_task(
                self._finish_audio(request_id, reason, log_message)
            )
        # Cancellation must not split terminal emission from state cleanup.
        await asyncio.shield(self._finish_task)

    async def send_tts_audio_end(self, *args, **kwargs) -> None:
        # A failed usage/dump cleanup may retry the terminal path after emission.
        if not self._terminal_audio_sent:
            await super().send_tts_audio_end(*args, **kwargs)
            self._terminal_audio_sent = True

    async def _finish_audio(
        self,
        request_id: str,
        reason: TTSAudioEndReason,
        log_message: str | None,
    ) -> None:
        self.total_audio_bytes = self._emitted_audio_bytes
        # The base PCMWriter may retain tail bytes while a write is in flight.
        # Its cleanup flush then writes those bytes on this second pass.
        recorder = self.recorder_map.get(request_id)
        if recorder:
            await recorder.flush()
            if reason == TTSAudioEndReason.INTERRUPTED:
                await recorder.flush()
                # Discard the received chunk if its frame send was cancelled.
                if os.path.exists(recorder.file_name):
                    await asyncio.to_thread(
                        os.truncate,
                        recorder.file_name,
                        self._dump_start_offset + self._emitted_audio_bytes,
                    )

        await super()._send_audio_end_and_finish(
            request_id=request_id,
            reason=reason,
            log_message=log_message,
        )
