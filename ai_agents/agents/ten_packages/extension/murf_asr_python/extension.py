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

from .config import MurfASRConfig
from .murf_asr import MurfASRClient, MurfASRError


MODULE_NAME = "murf_asr"
LANGUAGE_MAP = {
    "en": "en-US",
    "en-IN": "en-US",
    "en_IN": "en-US",
    "en-US": "en-US",
    "en_US": "en-US",
    "hi": "hi-IN",
    "ta": "ta-IN",
    "te": "te-IN",
    "kn": "kn-IN",
    "ml": "ml-IN",
    "mr": "mr-IN",
    "bn": "bn-IN",
    "gu": "gu-IN",
    "pa": "pa-IN",
}


def _normalize_language(language_code: str) -> str:
    """Normalize Murf response and configured language aliases for TEN."""
    language_code = language_code.strip()
    return LANGUAGE_MAP.get(
        language_code,
        LANGUAGE_MAP.get(language_code.replace("_", "-"), language_code),
    )


class MurfASRExtension(AsyncASRBaseExtension):
    """Realtime Murf Finch STT adapter."""

    def __init__(self, name: str) -> None:
        super().__init__(name)
        self.config: MurfASRConfig | None = None
        self.client: MurfASRClient | None = None
        self.connected = False
        self._receive_task: asyncio.Task[None] | None = None
        self._keepalive_task: asyncio.Task[None] | None = None
        self._reconnect_task: asyncio.Task[None] | None = None
        self._stopping = False
        self._generation = 0
        self._audio_buffer = bytearray()
        self._audio_lock = asyncio.Lock()
        self._last_audio_send_at = 0.0
        self._sent_audio_bytes = 0
        self._finalize_event: asyncio.Event | None = None
        self._finalize_lock = asyncio.Lock()
        self._connect_started_at = 0.0
        self._audio_dumper: Dumper | None = None

    @override
    def vendor(self) -> str:
        return "murf"

    @override
    def vendor_metadata(self) -> dict[str, Any]:
        if self.config is None:
            return {}
        return {
            "url": self.config.url,
            "model": self.config.model,
            "language": self.config.language,
            "sample_rate": self.config.sample_rate,
        }

    @override
    async def on_init(self, ten_env: AsyncTenEnv) -> None:
        await super().on_init(ten_env)
        try:
            config_json, error = await ten_env.get_property_to_json("")
            if error:
                raise ValueError(str(error))
            self.config = MurfASRConfig.model_validate_json(config_json)
            self.config.update_params()
            if self.config.dump:
                dump_path = self.config.dump_path or "/tmp"
                self._audio_dumper = Dumper(
                    os.path.join(dump_path, "murf_asr_in.pcm")
                )
                await self._audio_dumper.start()
            ten_env.log_info(
                f"Murf ASR config: {self.config.to_str()}",
                category=LOG_CATEGORY_KEY_POINT,
            )
        except Exception as exc:
            self.config = None
            await self.send_asr_error(
                ModuleError(
                    module=MODULE_NAME,
                    code=ModuleErrorCode.FATAL_ERROR.value,
                    message=f"Invalid Murf ASR configuration: {exc}",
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
        client = MurfASRClient(self.config)
        self.client = client
        generation = self._generation + 1
        self._generation = generation
        try:
            await client.connect()
            if self._stopping or generation != self._generation:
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
            self._keepalive_task = asyncio.create_task(
                self._keepalive_loop(client, generation)
            )
            await self._flush_buffered_frames()
        except MurfASRError as exc:
            self.connected = False
            await client.close()
            await self.on_disconnected(
                code=ModuleErrorCode.NON_FATAL_ERROR.value,
                message="Murf ASR connection failed",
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
        self._generation += 1
        for task_name in ("_receive_task", "_keepalive_task"):
            task = getattr(self, task_name)
            setattr(self, task_name, None)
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

    def _frame_bytes(self) -> int:
        if self.config is None:
            return 640
        return (
            self.config.sample_rate * 2 * self.config.frame_duration_ms // 1000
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
        frame_bytes = self._frame_bytes()
        frame_duration = frame_bytes / (self.input_audio_sample_rate() * 2)
        while len(self._audio_buffer) >= frame_bytes:
            chunk = bytes(self._audio_buffer[:frame_bytes])
            del self._audio_buffer[:frame_bytes]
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
        except MurfASRError as exc:
            self.connected = False
            await self.on_disconnected(
                code=ModuleErrorCode.NON_FATAL_ERROR.value,
                message="Murf ASR connection lost",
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
                            self._frame_bytes(), b"\0"
                        )
                        self._audio_buffer.clear()
                        await self.client.send_audio(padded)
                        self._sent_audio_bytes += len(padded)
                    await self.client.send_control({"type": "Finalize"})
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
                    self.ten_env.log_warn("Murf ASR finalize timed out")
                await self.send_asr_finalize_end()
            except MurfASRError as exc:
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
        self, client: MurfASRClient, generation: int
    ) -> None:
        try:
            while not self._stopping and generation == self._generation:
                payload = await client.recv()
                await self._handle_message(payload)
        except asyncio.CancelledError:
            return
        except MurfASRError as exc:
            if not self._stopping and generation == self._generation:
                self.connected = False
                await self.on_disconnected(
                    code=ModuleErrorCode.NON_FATAL_ERROR.value,
                    message="Murf ASR connection closed",
                    vendor_info=ModuleErrorVendorInfo(
                        vendor=self.vendor(), code=exc.code, message=exc.message
                    ),
                )
                self._schedule_reconnect()

    async def _keepalive_loop(
        self, client: MurfASRClient, generation: int
    ) -> None:
        try:
            while (
                not self._stopping
                and generation == self._generation
                and self.config is not None
            ):
                await asyncio.sleep(self.config.keepalive_interval_sec)
                if self.is_connected():
                    await client.send_control({"type": "KeepAlive"})
        except (asyncio.CancelledError, MurfASRError):
            return

    async def _handle_message(self, payload: dict[str, Any]) -> None:
        message_type = payload.get("type")
        if message_type == "QuotaWarning":
            self.ten_env.log_warn(
                f"Murf ASR quota warning: {payload.get('remaining_funds')}"
            )
            return
        if message_type not in {"partial", "final"}:
            return
        text = str(payload.get("transcript", ""))
        raw_event = payload.get("rawEvent")
        if not isinstance(raw_event, dict):
            raw_event = {}
        final = message_type == "final"
        language_code = str(
            raw_event.get("language")
            or (self.config.language if self.config else "")
        )
        language = _normalize_language(language_code)
        start_ms = max(
            0, int(float(raw_event.get("audio_window_start", 0)) * 1000)
        )
        end_ms = max(0, int(float(raw_event.get("audio_window_end", 0)) * 1000))
        metadata = copy.deepcopy(self.metadata or {})
        asr_info = metadata.get("asr_info")
        if not isinstance(asr_info, dict):
            asr_info = {}
        asr_info.update(
            {
                "vendor": self.vendor(),
                "model": self.config.model if self.config else "",
                "turn_index": raw_event.get("turn_index", 0),
                "sequence_id": raw_event.get("sequence_id", 0),
                "trigger": raw_event.get("trigger", ""),
                "provider_request_id": raw_event.get(
                    "request_id", self.client.request_id if self.client else ""
                ),
            }
        )
        metadata["asr_info"] = asr_info
        await self.send_asr_result(
            ASRResult(
                text=text,
                final=final,
                start_ms=start_ms,
                duration_ms=max(0, end_ms - start_ms),
                language=language,
                words=[],
                metadata=metadata,
            )
        )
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
                    self.ten_env.log_warn(f"Murf ASR reconnect failed: {exc}")
                if self.is_connected():
                    return
                delay = min(delay * 2, 8.0)
        finally:
            self._reconnect_task = None
