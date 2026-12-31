#
# This file is part of TEN Framework, an open source project.
# Licensed under the Apache License, Version 2.0.
#

import asyncio
import re
from typing import Optional, Callable

import numpy as np
import funasr
from funasr.utils.postprocess_utils import rich_transcription_postprocess


class FunASRClient:
    """Client for local FunASR ASR processing (SenseVoice / Fun-ASR-Nano / Paraformer)."""

    def __init__(
        self,
        model: str = "iic/SenseVoiceSmall",
        device: str = "cpu",
        language: str = "auto",
        use_itn: bool = True,
        sample_rate: int = 16000,
        on_result_callback: Optional[Callable] = None,
        on_error_callback: Optional[Callable] = None,
        logger: Optional[any] = None,
    ):
        self.model_id = model
        self.device = device
        self.language = language
        self.use_itn = use_itn
        self.sample_rate = sample_rate
        self.on_result_callback = on_result_callback
        self.on_error_callback = on_error_callback
        self.logger = logger

        self.model: Optional[funasr.AutoModel] = None
        self.audio_buffer = bytearray()
        self._processed_samples = 0
        self.is_connected_flag = False
        self.processing_lock = asyncio.Lock()

        # Buffer settings
        self.min_audio_length_ms = 1000  # Minimum 1 second of audio
        self.max_audio_length_ms = 30000  # Maximum 30 seconds per chunk

    async def connect(self) -> None:
        """Load the local FunASR model (off the event loop)."""
        try:
            if self.logger:
                self.logger.log_info(
                    f"Loading FunASR model: {self.model_id} on {self.device}"
                )

            loop = asyncio.get_event_loop()
            self.model = await loop.run_in_executor(
                None,
                lambda: funasr.AutoModel(
                    model=self.model_id,
                    device=self.device,
                    disable_update=True,
                ),
            )

            self.is_connected_flag = True
            if self.logger:
                self.logger.log_info("FunASR model loaded successfully")

        except Exception as e:
            self.is_connected_flag = False
            if self.logger:
                self.logger.log_error(f"Failed to load FunASR model: {e}")
            raise

    async def disconnect(self) -> None:
        """Clean up resources"""
        async with self.processing_lock:
            self.is_connected_flag = False
            self.model = None
            self.audio_buffer.clear()
            self._processed_samples = 0
        if self.logger:
            self.logger.log_info("FunASR client disconnected")

    def is_connected(self) -> bool:
        """Check if model is loaded"""
        return self.is_connected_flag and self.model is not None

    @property
    def processed_audio_duration_ms(self) -> int:
        return self._processed_samples * 1000 // self.sample_rate

    def _window_ready(self) -> bool:
        """End a turn on a pause or the window limit, not every second."""
        count = len(self.audio_buffer) // 2
        duration_ms = count * 1000 // self.sample_rate
        if duration_ms >= self.max_audio_length_ms:
            return True
        if duration_ms < self.min_audio_length_ms:
            return False

        # A quiet 600 ms tail (about -50 dBFS RMS) after louder audio is
        # a fallback for graphs without explicit finalize events. Keep all
        # samples, including quiet speech and the tail, for transcription.
        pcm = np.frombuffer(self.audio_buffer, dtype=np.int16, count=count)
        tail = max(1, self.sample_rate * 600 // 1000)
        if np.mean(np.square(pcm[-tail:], dtype=np.float32)) > 100**2:
            return False
        if not pcm.any():
            return True
        prefix = pcm[:-tail]
        return bool(
            prefix.size and (prefix.max() >= 1024 or prefix.min() <= -1024)
        )

    async def send_audio(self, audio_data: bytes) -> None:
        """Buffer one PCM frame, processing at most one complete window."""
        async with self.processing_lock:
            if not self.is_connected():
                return
            self.audio_buffer.extend(audio_data)
            if self._window_ready():
                await self._process_audio()

    async def _process_audio(self, *, drain: bool = False) -> None:
        """Process one window or drain all complete samples under the caller's lock."""
        max_samples = max(
            1, self.max_audio_length_ms * self.sample_rate // 1000
        )
        while len(self.audio_buffer) >= 2:
            # Consume the window before inference so a failed chunk cannot
            # stall the drain or shift the timestamps of later results.
            byte_count = min(len(self.audio_buffer) // 2, max_samples) * 2
            audio_bytes = bytes(self.audio_buffer[:byte_count])
            del self.audio_buffer[:byte_count]

            # Derive both endpoints from cumulative samples. This avoids
            # losing fractional milliseconds on every chunk, even on errors.
            start_ms = self.processed_audio_duration_ms
            self._processed_samples += byte_count // 2
            duration_ms = self.processed_audio_duration_ms - start_ms
            pcm = np.frombuffer(audio_bytes, dtype=np.int16)
            if not pcm.any():
                # The model can hallucinate words on digital silence.
                if drain:
                    continue
                break

            try:
                audio_np = pcm.astype(np.float32) / 32768.0

                # Run inference in a thread pool to avoid blocking the loop
                loop = asyncio.get_event_loop()
                res = await loop.run_in_executor(
                    None,
                    lambda: self.model.generate(
                        input=audio_np,
                        language=self.language,
                        use_itn=self.use_itn,
                    ),
                )

                # SenseVoice output carries tags like <|zh|><|NEUTRAL|>...; strip them.
                result = res[0] if res else {}
                raw_text = result.get("text", "")
                text = rich_transcription_postprocess(raw_text).strip()
                detected_language = self._extract_language(raw_text, result)

                if text and self.on_result_callback:
                    await self.on_result_callback(
                        text=text,
                        start_ms=start_ms,
                        duration_ms=duration_ms,
                        language=detected_language or self.language,
                        final=True,
                    )

            except Exception as e:
                if self.logger:
                    self.logger.log_error(f"Error processing audio: {e}")
                if self.on_error_callback:
                    await self.on_error_callback(str(e))

            if not drain:
                break

    @staticmethod
    def _extract_language(raw_text: str, result: dict) -> str:
        language = result.get("language") or result.get("lang")
        if language:
            return str(language)

        match = re.match(r"^<\|([a-z]{2,3})\|>", raw_text)
        return match.group(1) if match else ""

    async def finalize(self) -> None:
        """Drain buffered PCM, keeping a split sample for the next write."""
        async with self.processing_lock:
            await self._process_audio(drain=True)
