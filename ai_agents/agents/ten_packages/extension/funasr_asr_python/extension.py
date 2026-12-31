#
# This file is part of TEN Framework, an open source project.
# Licensed under the Apache License, Version 2.0.
#

import asyncio
import json
import os
from time import monotonic
from typing import Optional
from typing_extensions import override

from ten_runtime import AsyncTenEnv, AudioFrame, Data
from ten_ai_base.asr import (
    ASRBufferConfig,
    ASRBufferConfigModeKeep,
    ASRResult,
    AsyncASRBaseExtension,
)
from ten_ai_base.message import (
    ModuleError,
    ModuleErrorVendorInfo,
    ModuleErrorCode,
)
from ten_ai_base.const import (
    DATA_IN_ASR_FINALIZE,
    PROPERTY_KEY_METADATA,
    LOG_CATEGORY_VENDOR,
    LOG_CATEGORY_KEY_POINT,
)
from ten_ai_base.dumper import Dumper

from .config import FunASRConfig
from .const import MODULE_NAME_ASR, DUMP_FILE_NAME
from .funasr_client import FunASRClient


class FunASRExtension(AsyncASRBaseExtension):
    """FunASR ASR Extension using a local FunASR model (SenseVoice / Fun-ASR-Nano / Paraformer)."""

    def __init__(self, name: str):
        super().__init__(name)
        self.config: Optional[FunASRConfig] = None
        self.client: Optional[FunASRClient] = None
        self.audio_dumper: Optional[Dumper] = None
        self._input_lock = asyncio.Lock()
        self._drained = asyncio.Event()
        self._drained.set()
        self._byte_remainder = 0
        self.sent_user_audio_duration_ms_before_last_reset: int = 0
        self._finalize_lock = asyncio.Lock()

    @override
    def vendor(self) -> str:
        """Get ASR vendor name"""
        return "funasr"

    @override
    async def on_init(self, ten_env: AsyncTenEnv) -> None:
        await super().on_init(ten_env)

        try:
            config_json, error = await ten_env.get_property_to_json("")
            if error:
                raise ValueError("Could not read extension properties")
            self.config = FunASRConfig.model_validate_json(config_json)
            # Only log validated, non-sensitive settings.
            ten_env.log_info(
                "config: "
                + self.config.model_dump_json(
                    include={"dump", "finalize_mode"}
                ),
                category=LOG_CATEGORY_KEY_POINT,
            )

            # Initialize audio dumper if enabled
            if self.config.dump:
                dump_file_path = os.path.join(
                    self.config.dump_path, DUMP_FILE_NAME
                )
                self.audio_dumper = Dumper(dump_file_path)
                await self.audio_dumper.start()

        except Exception as exc:
            # Validation exceptions can contain the complete input object.
            message = f"FunASR initialization failed ({type(exc).__name__})"
            ten_env.log_error(message)
            self.config = None
            self.auto_connect = False
            await self.send_asr_error(
                ModuleError(
                    module=MODULE_NAME_ASR,
                    code=ModuleErrorCode.FATAL_ERROR.value,
                    message=message,
                )
            )

    @override
    async def on_deinit(self, ten_env: AsyncTenEnv) -> None:
        await super().on_deinit(ten_env)
        if self.audio_dumper:
            await self.audio_dumper.stop()
            self.audio_dumper = None

    @override
    async def start_connection(self) -> None:
        """Start ASR connection (load the local FunASR model)"""
        if self.config is None:
            await self.on_disconnected(
                code=ModuleErrorCode.FATAL_ERROR.value,
                message="FunASR initialization failed",
            )
            return
        self.ten_env.log_info("Starting FunASR connection")

        try:
            # Stop existing connection
            if self.is_connected():
                await self.stop_connection()

            # Get configuration parameters
            model = self.config.params.get("model", "iic/SenseVoiceSmall")
            device = self.config.params.get("device", "cpu")
            language = self.config.model_language
            use_itn = self.config.params.get("use_itn", True)
            sample_rate = self.config.params.get("sample_rate", 16000)

            # Create client
            self.client = FunASRClient(
                model=model,
                device=device,
                language=language,
                use_itn=use_itn,
                sample_rate=sample_rate,
                on_result_callback=self._on_result,
                on_error_callback=self._on_error,
                logger=self.ten_env,
            )

            started = monotonic()
            await self.client.connect()

            self.sent_user_audio_duration_ms_before_last_reset += (
                self.audio_timeline.get_total_user_audio_duration()
            )
            self.audio_timeline.reset()
            self._byte_remainder = 0
            await self.on_connected()
            await self.send_connect_delay_metrics(
                int((monotonic() - started) * 1000)
            )

            self.ten_env.log_info(
                "FunASR connection established",
                category=LOG_CATEGORY_VENDOR,
            )

        except Exception as e:
            self.ten_env.log_error(f"Failed to start FunASR connection: {e}")
            self.client = None
            await self.send_asr_error(
                ModuleError(
                    module=MODULE_NAME_ASR,
                    code=ModuleErrorCode.FATAL_ERROR.value,
                    message=str(e),
                ),
            )
            await self.on_disconnected(
                code=ModuleErrorCode.FATAL_ERROR.value,
                message=str(e),
                vendor_info=ModuleErrorVendorInfo(
                    vendor=self.vendor(),
                    code="model_load_failed",
                    message=str(e),
                ),
            )

    @override
    async def stop_connection(self) -> None:
        """Stop ASR connection"""
        self.ten_env.log_info("Stopping FunASR connection")
        try:
            if self.client:
                await self.client.disconnect()
                self.client = None
            await self.on_disconnected(code=0, message="stopped")
            self.ten_env.log_info("FunASR connection stopped")
        except Exception as e:
            self.ten_env.log_error(f"Error stopping FunASR connection: {e}")

    @override
    def is_connected(self) -> bool:
        """Check connection status"""
        return self.client is not None and self.client.is_connected()

    @override
    def input_audio_sample_rate(self) -> int:
        """Input audio sample rate"""
        return 16000

    @override
    def buffer_strategy(self) -> ASRBufferConfig:
        """Buffer strategy configuration"""
        return ASRBufferConfigModeKeep(byte_limit=1024 * 1024 * 10)

    @override
    async def send_audio(
        self, frame: AudioFrame, _session_id: str | None
    ) -> bool:
        """Send audio data"""
        if not self.is_connected() or not self.client:
            return False

        try:
            buf = frame.lock_buf()
            try:
                audio_data = bytes(buf)
            finally:
                frame.unlock_buf(buf)

            if self.audio_dumper:
                await self.audio_dumper.push_bytes(audio_data)

            # The local client may call back before send_audio returns.
            # Carry sub-millisecond PCM across frames, including split samples.
            duration, self._byte_remainder = divmod(
                self._byte_remainder + len(audio_data),
                self.input_audio_sample_rate() * 2 // 1000,
            )
            if duration:
                self.audio_timeline.add_user_audio(duration)
            await self.client.send_audio(audio_data)
            return True
        except Exception as e:
            self.ten_env.log_error(f"Error sending audio to FunASR: {e}")
            return False

    @override
    async def on_audio_frame(
        self, ten_env: AsyncTenEnv, audio_frame: AudioFrame
    ) -> None:
        async with self._input_lock:
            await super().on_audio_frame(ten_env, audio_frame)
            if not self.audio_frames_queue.empty():
                self._drained.clear()

    @override
    async def _handle_audio_frame(
        self, ten_env: AsyncTenEnv, audio_frame: AudioFrame
    ) -> None:
        # TEN queues frames, but delivers finalize directly to on_data.
        try:
            await super()._handle_audio_frame(ten_env, audio_frame)
        finally:
            if self.audio_frames_queue.empty():
                self._drained.set()

    @override
    async def on_data(self, ten_env: AsyncTenEnv, data: Data) -> None:
        if data.get_name() != DATA_IN_ASR_FINALIZE:
            await super().on_data(ten_env, data)
            return

        # Serialize before the base assigns its shared finalize_id. Later
        # frames must not overwrite the metadata of a pending completion.
        async with self._input_lock:
            await self._drained.wait()
            previous = self.metadata
            raw, error = data.get_property_to_json(PROPERTY_KEY_METADATA)
            if raw and not error:
                try:
                    metadata = json.loads(raw)
                    if isinstance(metadata, dict):
                        self.metadata = metadata
                except json.JSONDecodeError:
                    ten_env.log_warn("Invalid FunASR finalize metadata")
            try:
                await super().on_data(ten_env, data)
            finally:
                self.metadata = previous

    @override
    async def on_stop(self, ten_env: AsyncTenEnv) -> None:
        self._drained.set()
        await super().on_stop(ten_env)

    @override
    async def finalize(self, _session_id: str | None) -> None:
        """Finalize recognition"""
        async with self._finalize_lock:
            try:
                # Both finalize modes drain local PCM without injecting audio
                # or discarding the loaded model.
                if self.client:
                    await self.client.finalize()
            finally:
                await self.send_asr_finalize_end()

    async def _on_result(
        self,
        text: str,
        start_ms: int,
        duration_ms: int,
        language: str,
        final: bool,
    ) -> None:
        """Handle recognition result callback"""
        try:
            if not text:
                return

            # Calculate actual start time using audio timeline
            actual_start_ms = int(
                self.audio_timeline.get_audio_duration_before_time(start_ms)
                + self.sent_user_audio_duration_ms_before_last_reset
            )

            # Create ASR result
            asr_result = ASRResult(
                text=text,
                final=final,
                start_ms=actual_start_ms,
                duration_ms=duration_ms,
                language=(
                    self.config.normalize_language(language)
                    if self.config
                    else language
                ),
                words=[],
            )

            await self.send_asr_result(asr_result)

        except Exception as e:
            self.ten_env.log_error(f"Error processing FunASR result: {e}")

    async def _on_error(self, error_msg: str) -> None:
        """Handle error callback"""
        self.ten_env.log_error(
            f"vendor_error: {error_msg}",
            category=LOG_CATEGORY_VENDOR,
        )

        # Send error information
        await self.send_asr_error(
            ModuleError(
                module=MODULE_NAME_ASR,
                code=ModuleErrorCode.NON_FATAL_ERROR.value,
                message=error_msg,
            ),
            ModuleErrorVendorInfo(
                vendor=self.vendor(),
                code="inference_failed",
                message=error_msg,
            ),
        )
