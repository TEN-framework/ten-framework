from __future__ import annotations

import asyncio
import os
import time
from typing import Any

from ten_ai_base.const import LOG_CATEGORY_KEY_POINT
from ten_ai_base.helper import PCMWriter
from ten_ai_base.message import (
    ModuleError,
    ModuleErrorCode,
    ModuleErrorVendorInfo,
    ModuleType,
    TTSAudioEndReason,
)
from ten_ai_base.struct import TTSTextInput
from ten_ai_base.tts2 import AsyncTTS2BaseExtension
from ten_runtime import AsyncTenEnv

from .config import GnaniTTSConfig
from .gnani_tts import GnaniTTSClient, GnaniTTSError


class GnaniTTSExtension(AsyncTTS2BaseExtension):
    """Realtime Timbre TTS adapter that emits raw PCM16 audio to TEN."""

    def __init__(self, name: str) -> None:
        super().__init__(name)
        self.config: GnaniTTSConfig | None = None
        self.client: GnaniTTSClient | None = None
        self._text_buffers: dict[str, list[str]] = {}
        self._current_request_id: str | None = None
        self._active_audio_started = False
        self._active_audio_bytes = 0
        self._audio_start_monotonic: float | None = None
        self._request_send_monotonic: float | None = None
        self._pcm_remainder = b""
        self._recorders: dict[str, PCMWriter] = {}
        self._stopping = False
        self._request_generation = 0
        self._audio_end_request_id: str | None = None
        self._audio_lifecycle_lock = asyncio.Lock()

    def vendor(self) -> str:
        return "gnani"

    def vendor_metadata(self) -> dict[str, Any]:
        if self.config is None:
            return {}
        return {
            "url": self.config.url,
            "model": self.config.model,
            "voice": self.config.voice,
            "language": self.config.language,
            "sample_rate": self.config.sample_rate,
        }

    def synthesize_audio_sample_rate(self) -> int:
        return self.config.sample_rate if self.config else 24000

    def synthesize_audio_channels(self) -> int:
        return self.config.channels if self.config else 1

    def synthesize_audio_sample_width(self) -> int:
        return self.config.sample_width if self.config else 2

    async def on_init(self, ten_env: AsyncTenEnv) -> None:
        try:
            await super().on_init(ten_env)
            config_json, error = await ten_env.get_property_to_json("")
            if error:
                raise ValueError(str(error))
            self.config = GnaniTTSConfig.model_validate_json(config_json)
            self.config.update_params()
            ten_env.log_info(
                f"Gnani TTS config: {self.config.to_str()}",
                category=LOG_CATEGORY_KEY_POINT,
            )
            self.client = GnaniTTSClient(self.config)
            last_error: GnaniTTSError | None = None
            for attempt in range(3):
                try:
                    await self.on_connecting()
                    await self.client.connect()
                    await self.on_connected()
                    last_error = None
                    break
                except GnaniTTSError as exc:
                    last_error = exc
                    await self.client.close()
                    await self.on_disconnected(
                        message="Gnani TTS startup connection failed"
                    )
                    if attempt < 2:
                        await asyncio.sleep(0.5 * (2**attempt))
            if last_error is not None:
                raise last_error
        except Exception as exc:
            ten_env.log_error(f"Gnani TTS initialization failed: {exc}")
            await self.send_tts_error(
                request_id="",
                error=ModuleError(
                    message=f"Gnani TTS initialization failed: {exc}",
                    module=ModuleType.TTS,
                    code=ModuleErrorCode.FATAL_ERROR.value,
                    vendor_info=ModuleErrorVendorInfo(vendor=self.vendor()),
                ),
            )

    async def on_stop(self, ten_env: AsyncTenEnv) -> None:
        self._stopping = True
        self._request_generation += 1
        await self._close_client()
        await self._flush_recorders()
        await super().on_stop(ten_env)

    async def on_deinit(self, ten_env: AsyncTenEnv) -> None:
        self._stopping = True
        self._request_generation += 1
        await self._close_client()
        await self._flush_recorders()
        await super().on_deinit(ten_env)

    async def _close_client(self) -> None:
        if self.client is not None:
            await self.client.close()
        await self.on_disconnected(message="closed")

    async def _ensure_client(self) -> None:
        if self.client is None or self.config is None:
            raise GnaniTTSError("Gnani TTS is not initialized")
        if self.client.ws is None:
            delay = 0.25
            for attempt in range(3):
                try:
                    await self.on_connecting()
                    await self.client.connect()
                    await self.on_connected()
                    return
                except GnaniTTSError:
                    await self.on_disconnected(message="reconnect failed")
                    if attempt == 2:
                        raise
                    await asyncio.sleep(delay)
                    delay *= 2

    def _pcm_duration_ms(self) -> int:
        denominator = (
            self.synthesize_audio_sample_rate()
            * self.synthesize_audio_channels()
            * self.synthesize_audio_sample_width()
        )
        return int(self._active_audio_bytes * 1000 / denominator)

    def _dump_path(self, request_id: str) -> str:
        assert self.config is not None
        dump_path = self.config.dump_path or "/tmp"
        os.makedirs(dump_path, exist_ok=True)
        safe_id = "".join(
            ch if ch.isalnum() or ch in "-_" else "_" for ch in request_id
        )
        return os.path.join(dump_path, f"gnani_dump_{safe_id}.pcm")

    async def _get_recorder(self, request_id: str) -> PCMWriter | None:
        if self.config is None or not self.config.dump:
            return None
        recorder = self._recorders.get(request_id)
        if recorder is None:
            recorder = PCMWriter(self._dump_path(request_id))
            self._recorders[request_id] = recorder
        return recorder

    async def _flush_recorders(self) -> None:
        for request_id, recorder in list(self._recorders.items()):
            try:
                await recorder.flush()
            finally:
                self._recorders.pop(request_id, None)

    async def _flush_recorder(self, request_id: str) -> None:
        recorder = self._recorders.pop(request_id, None)
        if recorder is not None:
            await recorder.flush()

    async def _finish_error(
        self, request_id: str, exc: GnaniTTSError, generation: int
    ) -> None:
        if (
            generation != self._request_generation
            or request_id != self._current_request_id
            or self._audio_end_request_id is not None
        ):
            return
        vendor_info = ModuleErrorVendorInfo(
            vendor=self.vendor(), code=exc.code, message=exc.message
        )
        error = ModuleError(
            message=exc.message,
            module=ModuleType.TTS,
            code=ModuleErrorCode.NON_FATAL_ERROR.value,
            vendor_info=vendor_info,
        )
        await self.send_tts_error(request_id, error)
        if generation != self._request_generation:
            return
        await self._flush_recorder(request_id)
        if generation != self._request_generation:
            return
        if self._active_audio_started:
            interval = int(
                (
                    time.monotonic()
                    - (self._audio_start_monotonic or time.monotonic())
                )
                * 1000
            )
            await self._send_tts_audio_end_once(
                request_id=request_id,
                request_event_interval_ms=max(0, interval),
                request_total_audio_duration_ms=self._pcm_duration_ms(),
                reason=TTSAudioEndReason.ERROR,
            )
        if generation != self._request_generation:
            return
        await self.finish_request(request_id, reason=TTSAudioEndReason.ERROR)

    async def _send_tts_audio_end_once(
        self,
        request_id: str,
        request_event_interval_ms: int,
        request_total_audio_duration_ms: int,
        reason: TTSAudioEndReason,
    ) -> bool:
        async with self._audio_lifecycle_lock:
            if self._audio_end_request_id == request_id:
                return False
            self._audio_end_request_id = request_id
            await self.send_tts_audio_end(
                request_id=request_id,
                request_event_interval_ms=request_event_interval_ms,
                request_total_audio_duration_ms=request_total_audio_duration_ms,
                reason=reason,
            )
            return True

    async def request_tts(self, t: TTSTextInput) -> None:
        request_id = t.request_id
        if t.text:
            self._text_buffers.setdefault(request_id, []).append(t.text)
        if not t.text_input_end:
            return

        text = "".join(self._text_buffers.pop(request_id, []))
        self._request_generation += 1
        generation = self._request_generation
        self._current_request_id = request_id
        self._active_audio_started = False
        self._active_audio_bytes = 0
        self._audio_start_monotonic = None
        self._request_send_monotonic = None
        self._pcm_remainder = b""
        self._audio_end_request_id = None
        self.metrics_add_output_characters(len(text))

        if not text.strip():
            await self._send_tts_audio_end_once(
                request_id=request_id,
                request_event_interval_ms=0,
                request_total_audio_duration_ms=0,
                reason=TTSAudioEndReason.REQUEST_END,
            )
            await self.finish_request(request_id)
            self._current_request_id = None
            self._request_send_monotonic = None
            self._pcm_remainder = b""
            return

        try:
            await self._ensure_client()
            self.client.before_send = lambda: setattr(
                self, "_request_send_monotonic", time.monotonic()
            )
            recorder = await self._get_recorder(request_id)
            client = self.client
            assert client is not None
            provider_request_id = ""
            async for event in client.synthesize(text):
                if generation != self._request_generation:
                    return
                if event.get("type") == "start":
                    provider_request_id = str(event.get("request_id", ""))
                    continue
                if event.get("type") != "audio":
                    continue
                audio = event.get("audio", b"")
                if not isinstance(audio, bytes) or not audio:
                    continue
                received_monotonic = event.get("_received_monotonic")
                combined = self._pcm_remainder + audio
                unit = (
                    self.synthesize_audio_sample_width()
                    * self.synthesize_audio_channels()
                )
                valid_length = len(combined) - (len(combined) % unit)
                self._pcm_remainder = combined[valid_length:]
                audio = combined[:valid_length]
                if not audio:
                    continue
                if not self._active_audio_started:
                    first_audio_monotonic = (
                        received_monotonic
                        if isinstance(received_monotonic, (int, float))
                        else time.monotonic()
                    )
                    extra_metadata = (
                        {"provider_request_id": provider_request_id}
                        if provider_request_id
                        else None
                    )
                    async with self._audio_lifecycle_lock:
                        self._active_audio_started = True
                        await self.send_tts_audio_start(
                            request_id=request_id,
                            extra_metadata=extra_metadata,
                        )
                        self._audio_start_monotonic = time.monotonic()
                    if generation != self._request_generation:
                        return
                    ttfb = int(
                        (
                            first_audio_monotonic
                            - (
                                self._request_send_monotonic
                                or first_audio_monotonic
                            )
                        )
                        * 1000
                    )
                    await self.send_tts_ttfb_metrics(
                        request_id=request_id,
                        ttfb_ms=max(0, ttfb),
                        extra_metadata=extra_metadata,
                    )
                    if generation != self._request_generation:
                        return
                if recorder is not None:
                    await recorder.write(audio)
                self._active_audio_bytes += len(audio)
                self.metrics_add_recv_audio_chunks(audio)
                if generation != self._request_generation:
                    return
                await self.send_tts_audio_data(audio)

            if generation != self._request_generation:
                return
            if recorder is not None:
                await self._flush_recorder(request_id)
            interval = (
                int(
                    (
                        time.monotonic()
                        - (self._audio_start_monotonic or time.monotonic())
                    )
                    * 1000
                )
                if self._active_audio_started
                else 0
            )
            await self._send_tts_audio_end_once(
                request_id=request_id,
                request_event_interval_ms=max(0, interval),
                request_total_audio_duration_ms=self._pcm_duration_ms(),
                reason=TTSAudioEndReason.REQUEST_END,
            )
            await self.send_usage_metrics(request_id)
            await self.finish_request(request_id)
        except GnaniTTSError as exc:
            if generation != self._request_generation:
                return
            if self.client is None or self.client.ws is None:
                await self.on_disconnected(message="Gnani TTS connection lost")
            await self._finish_error(request_id, exc, generation)
        except Exception as exc:
            if generation != self._request_generation:
                return
            await self.on_disconnected(message="Gnani TTS connection lost")
            await self._finish_error(
                request_id, GnaniTTSError(str(exc)), generation
            )
        finally:
            if self._current_request_id == request_id:
                self._current_request_id = None
                self._request_send_monotonic = None
                self._pcm_remainder = b""

    async def cancel_tts(self) -> None:
        active_id = self._current_request_id or self.current_audio_request_id
        self._request_generation += 1
        await self._close_client()
        self._text_buffers.clear()
        if active_id:
            await self._flush_recorder(active_id)
        if active_id and self._active_audio_started:
            interval = int(
                (
                    time.monotonic()
                    - (self._audio_start_monotonic or time.monotonic())
                )
                * 1000
            )
            await self._send_tts_audio_end_once(
                request_id=active_id,
                request_event_interval_ms=max(0, interval),
                request_total_audio_duration_ms=self._pcm_duration_ms(),
                reason=TTSAudioEndReason.INTERRUPTED,
            )
            await self.send_usage_metrics(active_id)
        self._current_request_id = None
        self._pcm_remainder = b""
