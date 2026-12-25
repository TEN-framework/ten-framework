from __future__ import annotations

import asyncio
import copy
import os
import time
from typing import Any

from ten_ai_base.asr import (
    ASRBufferConfig,
    ASRBufferConfigModeKeep,
    ASRResult,
    AsyncASRBaseExtension,
)
from ten_ai_base.const import LOG_CATEGORY_KEY_POINT
from ten_ai_base.dumper import Dumper
from ten_ai_base.message import (
    ModuleError,
    ModuleErrorCode,
    ModuleErrorVendorInfo,
)
from ten_runtime import AsyncTenEnv, AudioFrame
from typing_extensions import override

from .config import GnaniASRConfig
from .gnani_asr import GnaniASRClient, GnaniASRError


FRAME_BYTES = 1024
MODULE_NAME = "gnani_asr"
RESULT_LANGUAGE_MAP = {"en-IN": "en-US"}


class GnaniASRExtension(AsyncASRBaseExtension):
    """Realtime Prisma v3 STT adapter using Gnani's WebSocket protocol."""

    def __init__(self, name: str) -> None:
        super().__init__(name)
        self.config: GnaniASRConfig | None = None
        self.client: GnaniASRClient | None = None
        self.connected = False
        self._receive_task: asyncio.Task[None] | None = None
        self._reconnect_task: asyncio.Task[None] | None = None
        self._stopping = False
        self._connection_generation = 0
        self._audio_buffer = bytearray()
        self._audio_lock = asyncio.Lock()
        self._last_audio_send_at = 0.0
        self._finalize_event: asyncio.Event | None = None
        self._finalize_lock = asyncio.Lock()
        self._connect_started_at = 0.0
        self._sent_audio_bytes = 0
        self._audio_dumper: Dumper | None = None

    @override
    def vendor(self) -> str:
        return "gnani"

    @override
    def vendor_metadata(self) -> dict[str, Any]:
        if self.config is None:
            return {}
        return {
            "url": self.config.url,
            "model": self.config.model,
            "language": self.config.language_code,
            "sample_rate": self.config.sample_rate,
        }

    @override
    async def on_init(self, ten_env: AsyncTenEnv) -> None:
        await super().on_init(ten_env)
        try:
            config_json, error = await ten_env.get_property_to_json("")
            if error:
                raise ValueError(str(error))
            self.config = GnaniASRConfig.model_validate_json(config_json)
            self.config.update_params()
            if self.config.dump:
                dump_path = self.config.dump_path or "/tmp"
                self._audio_dumper = Dumper(
                    os.path.join(dump_path, "gnani_asr_in.pcm")
                )
                await self._audio_dumper.start()
            ten_env.log_info(
                f"Gnani ASR config: {self.config.to_str()}",
                category=LOG_CATEGORY_KEY_POINT,
            )
        except Exception as exc:
            self.config = None
            await self.send_asr_error(
                ModuleError(
                    module=MODULE_NAME,
                    code=ModuleErrorCode.FATAL_ERROR.value,
                    message=f"Invalid Gnani ASR configuration: {exc}",
                    vendor_info=ModuleErrorVendorInfo(vendor=self.vendor()),
                )
            )

    @override
    async def on_stop(self, ten_env: AsyncTenEnv) -> None:
        self._stopping = True
        try:
            await super().on_stop(ten_env)
        finally:
            await self._stop_dumper()

    @override
    async def on_deinit(self, ten_env: AsyncTenEnv) -> None:
        self._stopping = True
        try:
            await self.stop_connection()
            await super().on_deinit(ten_env)
        finally:
            await self._stop_dumper()

    async def _stop_dumper(self) -> None:
        if self._audio_dumper is not None:
            await self._audio_dumper.stop()
            self._audio_dumper = None

    @override
    async def start_connection(self) -> None:
        if self.config is None or self._stopping:
            return
        await self.stop_connection()
        self._stopping = False
        self._connect_started_at = time.monotonic()
        client = GnaniASRClient(self.config)
        self.client = client
        generation = self._connection_generation + 1
        self._connection_generation = generation
        try:
            await client.connect()
            if self._stopping or generation != self._connection_generation:
                await client.close()
                return
            self.connected = True
            await self.on_connected()
            await self.send_connect_delay_metrics(
                int((time.monotonic() - self._connect_started_at) * 1000)
            )
            self._receive_task = asyncio.create_task(
                self._receive_loop(client, generation)
            )
            await self._flush_buffered_frames()
        except GnaniASRError as exc:
            if self.client is client:
                self.connected = False
            await client.close()
            await self.on_disconnected(
                code=ModuleErrorCode.NON_FATAL_ERROR.value,
                message="Gnani ASR connection failed",
                vendor_info=ModuleErrorVendorInfo(
                    vendor=self.vendor(), code=exc.code, message=exc.message
                ),
            )
            await self.send_asr_error(
                ModuleError(
                    module=MODULE_NAME,
                    code=ModuleErrorCode.NON_FATAL_ERROR.value,
                    message=exc.message,
                    vendor_info=ModuleErrorVendorInfo(
                        vendor=self.vendor(), code=exc.code, message=exc.message
                    ),
                )
            )
            self._schedule_reconnect()

    @override
    async def stop_connection(self) -> None:
        self._connection_generation += 1
        task, self._receive_task = self._receive_task, None
        if task is not None and task is not asyncio.current_task():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        reconnect, self._reconnect_task = self._reconnect_task, None
        if reconnect is not None and reconnect is not asyncio.current_task():
            reconnect.cancel()
            await asyncio.gather(reconnect, return_exceptions=True)
        self.connected = False
        client, self.client = self.client, None
        if client is not None:
            await client.close()

    @override
    def is_connected(self) -> bool:
        return (
            self.connected
            and self.client is not None
            and self.client.ws is not None
        )

    @override
    def input_audio_sample_rate(self) -> int:
        return self.config.sample_rate if self.config else 16000

    @override
    def buffer_strategy(self) -> ASRBufferConfig:
        return ASRBufferConfigModeKeep(
            byte_limit=max(self.input_audio_sample_rate() * 2 * 10, 1024 * 1024)
        )

    async def _flush_buffered_frames(self) -> None:
        while self.is_connected() and not self.buffered_frames.empty():
            try:
                frame = self.buffered_frames.get_nowait()
            except asyncio.QueueEmpty:
                break
            self.buffered_frames_size -= len(frame.get_buf())
            await self.send_audio(frame, self.session_id)

    async def _clear_pending_audio(self) -> None:
        """Drop audio that belongs to a turn already finalized."""
        async with self._audio_lock:
            self._audio_buffer.clear()
        while True:
            try:
                self.buffered_frames.get_nowait()
            except asyncio.QueueEmpty:
                break
        self.buffered_frames_size = 0

    async def _send_frame_chunks(self, data: bytes) -> bool:
        if self.client is None or not self.is_connected():
            return False
        self._audio_buffer.extend(data)
        frame_duration = FRAME_BYTES / (self.input_audio_sample_rate() * 2)
        while len(self._audio_buffer) >= FRAME_BYTES:
            chunk = bytes(self._audio_buffer[:FRAME_BYTES])
            del self._audio_buffer[:FRAME_BYTES]
            if self.config and self.config.realtime_pacing:
                now = time.monotonic()
                due = self._last_audio_send_at + frame_duration
                if self._last_audio_send_at and due > now:
                    await asyncio.sleep(due - now)
            await self.client.send_audio(chunk)
            self._last_audio_send_at = time.monotonic()
            self._sent_audio_bytes += len(chunk)
        return True

    @override
    async def send_audio(
        self, frame: AudioFrame, _session_id: str | None
    ) -> bool:
        data = bytes(frame.get_buf())
        if not data:
            return False
        try:
            if self._audio_dumper is not None:
                await self._audio_dumper.push_bytes(data)
            async with self._audio_lock:
                return await self._send_frame_chunks(data)
        except GnaniASRError as exc:
            self.connected = False
            await self.on_disconnected(
                code=ModuleErrorCode.NON_FATAL_ERROR.value,
                message="Gnani ASR connection lost",
                vendor_info=ModuleErrorVendorInfo(
                    vendor=self.vendor(), code=exc.code, message=exc.message
                ),
            )
            await self.send_asr_error(
                ModuleError(
                    module=MODULE_NAME,
                    code=ModuleErrorCode.NON_FATAL_ERROR.value,
                    message=exc.message,
                    vendor_info=ModuleErrorVendorInfo(
                        vendor=self.vendor(), code=exc.code, message=exc.message
                    ),
                )
            )
            self._schedule_reconnect()
            return False

    @override
    async def finalize(self, _session_id: str | None) -> None:
        if not self.is_connected() or self.client is None:
            await self._clear_pending_audio()
            await self.send_asr_finalize_end()
            return
        async with self._finalize_lock:
            try:
                self._finalize_event = asyncio.Event()
                async with self._audio_lock:
                    if self._audio_buffer:
                        padded = bytes(self._audio_buffer).ljust(
                            FRAME_BYTES, b"\0"
                        )
                        self._audio_buffer.clear()
                        await self.client.send_audio(padded)
                        self._sent_audio_bytes += len(padded)
                    await self.client.send_control({"type": "commit"})
                try:
                    await asyncio.wait_for(
                        self._finalize_event.wait(),
                        timeout=(
                            self.config.finalize_timeout_sec
                            if self.config
                            else 5.0
                        ),
                    )
                except asyncio.TimeoutError:
                    self.ten_env.log_warn("Gnani ASR finalize timed out")
                await self.send_asr_finalize_end()
            except GnaniASRError as exc:
                await self.send_asr_error(
                    ModuleError(
                        module=MODULE_NAME,
                        code=ModuleErrorCode.NON_FATAL_ERROR.value,
                        message=exc.message,
                        vendor_info=ModuleErrorVendorInfo(
                            vendor=self.vendor(),
                            code=exc.code,
                            message=exc.message,
                        ),
                    )
                )
                await self.send_asr_finalize_end()
            finally:
                self._finalize_event = None

    async def _receive_loop(
        self, client: GnaniASRClient, generation: int
    ) -> None:
        try:
            while (
                not self._stopping and generation == self._connection_generation
            ):
                payload = await client.recv()
                await self._handle_message(payload)
        except asyncio.CancelledError:
            return
        except GnaniASRError as exc:
            if not self._stopping and generation == self._connection_generation:
                self.connected = False
                await self.on_disconnected(
                    code=ModuleErrorCode.NON_FATAL_ERROR.value,
                    message="Gnani ASR connection closed",
                    vendor_info=ModuleErrorVendorInfo(
                        vendor=self.vendor(), code=exc.code, message=exc.message
                    ),
                )
                self._schedule_reconnect()

    async def _handle_message(self, payload: dict[str, Any]) -> None:
        message_type = payload.get("type")
        if message_type in {
            "connected",
            "speech_start",
            "processing",
            "settings_updated",
        }:
            return
        if message_type != "transcript":
            return
        text = str(payload.get("text", ""))
        final = bool(payload.get("is_final", True))
        language = str(
            payload.get("detected_language_code")
            or (self.config.language_code if self.config else "")
        )
        language = RESULT_LANGUAGE_MAP.get(language, language)
        duration_ms = max(0, int(payload.get("audio_duration_ms", 0) or 0))
        metadata = copy.deepcopy(self.metadata or {})
        asr_info = metadata.get("asr_info")
        if not isinstance(asr_info, dict):
            asr_info = {}
        asr_info.update(
            {
                "vendor": self.vendor(),
                "model": self.config.model if self.config else "",
                "segment_id": payload.get("segment_id", ""),
                "utterance_id": payload.get("utterance_id", ""),
                "latency_ms": payload.get("latency", 0),
                "provider_request_id": (
                    self.client.request_id if self.client else ""
                ),
            }
        )
        metadata["asr_info"] = asr_info
        sent_duration_ms = int(
            self._sent_audio_bytes / (self.input_audio_sample_rate() * 2) * 1000
        )
        result = ASRResult(
            text=text,
            final=final,
            start_ms=max(0, sent_duration_ms - duration_ms),
            duration_ms=duration_ms,
            language=language,
            words=[],
            metadata=metadata,
        )
        await self.send_asr_result(result)
        if final and self._finalize_event is not None:
            self._finalize_event.set()

    def _schedule_reconnect(self) -> None:
        if self._stopping or self._reconnect_task is not None:
            return
        self._reconnect_task = asyncio.create_task(self._reconnect_loop())

    async def _reconnect_loop(self) -> None:
        delay = 0.5
        try:
            while not self._stopping:
                await asyncio.sleep(delay)
                try:
                    await self.start_connection()
                except Exception as exc:  # noqa: BLE001
                    self.ten_env.log_warn(f"Gnani ASR reconnect failed: {exc}")
                if self.is_connected():
                    return
                delay = min(delay * 2, 8.0)
        finally:
            self._reconnect_task = None
