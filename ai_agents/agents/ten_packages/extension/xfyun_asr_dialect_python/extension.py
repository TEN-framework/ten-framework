from datetime import datetime
import asyncio
import os
from typing import Optional, Dict, Any

from typing_extensions import override
from .const import (
    DUMP_FILE_NAME,
    MODULE_NAME_ASR,
)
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
from ten_runtime import (
    AsyncTenEnv,
    AudioFrame,
)
from ten_ai_base.const import (
    LOG_CATEGORY_VENDOR,
    LOG_CATEGORY_TRANSCRIPTS,
    LOG_CATEGORY_KEY_POINT,
)
from ten_ai_base.dumper import Dumper
from .reconnect_manager import ReconnectManager
from .recognition import XfyunWSRecognition, XfyunWSRecognitionCallback
from .config import XfyunDialectASRConfig


class _RecognitionCallback(XfyunWSRecognitionCallback):
    def __init__(self, extension: "XfyunDialectASRExtension", epoch: int):
        self.extension = extension
        self.epoch = epoch

    async def on_open(self):
        await self.extension.on_open(self.epoch)

    async def on_result(self, message_data):
        await self.extension.on_result(message_data, self.epoch)

    async def on_error(self, error_msg, error_code=None):
        await self.extension.on_error(error_msg, error_code, self.epoch)

    async def on_close(self):
        await self.extension.on_close(self.epoch)


class XfyunDialectASRExtension(
    AsyncASRBaseExtension, XfyunWSRecognitionCallback
):
    """Xfyun ASR Extension"""

    def __init__(self, name: str):
        super().__init__(name)
        self.recognition: Optional[XfyunWSRecognition] = None
        self.config: Optional[XfyunDialectASRConfig] = None
        self.audio_dumper: Optional[Dumper] = None
        self.sent_user_audio_duration_ms_before_last_reset: int = 0
        self.last_finalize_timestamp: int = 0

        # WPGS mode status variables
        self.wpgs_buffer: Dict[int, Dict[str, Any]] = (
            {}
        )  # Mapping from sequence number to data including text, bg, ed

        # Reconnection manager
        self.reconnect_manager: Optional[ReconnectManager] = None
        self._reconnect_task: asyncio.Task[None] | None = None
        self._recognition_lock = asyncio.Lock()
        self._recognition_epoch = 0
        self._init_failed = False

    @override
    async def on_stop(self, ten_env: AsyncTenEnv) -> None:
        self.stopped = True
        await self._cancel_reconnect_task()
        await super().on_stop(ten_env)

    @override
    async def on_deinit(self, ten_env: AsyncTenEnv) -> None:
        self.stopped = True
        await self._cancel_reconnect_task()
        await super().on_deinit(ten_env)
        if self.audio_dumper:
            await self.audio_dumper.stop()
            self.audio_dumper = None

    @override
    def vendor(self) -> str:
        """Get ASR vendor name"""
        return "xfyun_dialect"

    @override
    async def on_init(self, ten_env: AsyncTenEnv) -> None:
        await super().on_init(ten_env)

        # Initialize reconnection manager
        self.reconnect_manager = ReconnectManager(
            logger=ten_env,
            max_attempts=None,
            max_delay=(
                self.config.reconnect_max_delay
                if self.config is not None
                else 8.0
            ),
        )

        config_json, _ = await ten_env.get_property_to_json("")

        try:
            self.config = XfyunDialectASRConfig.model_validate_json(config_json)
            self.config.update(self.config.params)
            if self.reconnect_manager:
                self.reconnect_manager.max_delay = (
                    self.config.reconnect_max_delay
                )
            ten_env.log_info(
                f"Xfyun ASR config: {self.config.to_json(sensitive_handling=True)}",
                category=LOG_CATEGORY_KEY_POINT,
            )
            if self.config.dump:
                dump_file_path = os.path.join(
                    self.config.dump_path, DUMP_FILE_NAME
                )
                self.audio_dumper = Dumper(dump_file_path)

        except Exception as e:
            ten_env.log_error(f"Invalid Xfyun ASR config: {e}")
            self.config = XfyunDialectASRConfig.model_validate_json("{}")
            self._init_failed = True
            self.auto_connect = False
            await self.send_asr_error(
                ModuleError(
                    module=MODULE_NAME_ASR,
                    code=ModuleErrorCode.FATAL_ERROR.value,
                    message=str(e),
                ),
            )

    @override
    async def start_connection(self) -> None:
        """Start ASR connection"""
        if self.stopped or self._init_failed:
            return
        async with self._recognition_lock:
            if not self.stopped and not self._init_failed:
                await self._start_connection()

    async def _start_connection(self) -> None:
        assert self.config is not None
        self.ten_env.log_info("Starting Xfyun ASR connection")

        try:
            # Check required credentials for new API
            if not self.config.app_id or self.config.app_id.strip() == "":
                error_msg = (
                    "Xfyun App ID is required but not provided or is empty"
                )
                self.ten_env.log_error(error_msg)
                await self.send_asr_error(
                    ModuleError(
                        module=MODULE_NAME_ASR,
                        code=ModuleErrorCode.FATAL_ERROR.value,
                        message=error_msg,
                    ),
                )
                self._init_failed = True
                await self.on_disconnected(
                    code=ModuleErrorCode.FATAL_ERROR.value, message=error_msg
                )
                return

            if (
                not self.config.access_key_id
                or self.config.access_key_id.strip() == ""
            ):
                error_msg = "Xfyun Access Key ID is required but not provided or is empty"
                self.ten_env.log_error(error_msg)
                await self.send_asr_error(
                    ModuleError(
                        module=MODULE_NAME_ASR,
                        code=ModuleErrorCode.FATAL_ERROR.value,
                        message=error_msg,
                    ),
                )
                self._init_failed = True
                await self.on_disconnected(
                    code=ModuleErrorCode.FATAL_ERROR.value, message=error_msg
                )
                return

            if (
                not self.config.access_key_secret
                or self.config.access_key_secret.strip() == ""
            ):
                error_msg = "Xfyun Access Key Secret is required but not provided or is empty"
                self.ten_env.log_error(error_msg)
                await self.send_asr_error(
                    ModuleError(
                        module=MODULE_NAME_ASR,
                        code=ModuleErrorCode.FATAL_ERROR.value,
                        message=error_msg,
                    ),
                )
                self._init_failed = True
                await self.on_disconnected(
                    code=ModuleErrorCode.FATAL_ERROR.value, message=error_msg
                )
                return

            # Stop existing connection
            await self.stop_connection()

            # Start audio dumper
            if self.audio_dumper:
                await self.audio_dumper.start()

            xfyun_config = {
                "host": self.config.host,
                "lang": self.config.lang,
                "audio_encode": self.config.audio_encode,
                "samplerate": self.config.samplerate,
                "codec": self.config.codec,
                "multiFuncData": self.config.multiFuncData,
                "use_tts": self.config.use_tts,
                "nrtMode": self.config.nrtMode,
                "recognized_language": self.config.recognized_language,
            }

            # Create recognition instance with new API
            self.recognition = XfyunWSRecognition(
                app_id=self.config.app_id,
                access_key_id=self.config.access_key_id,
                access_key_secret=self.config.access_key_secret,
                audio_timeline=self.audio_timeline,
                ten_env=self.ten_env,
                config=xfyun_config,
                callback=_RecognitionCallback(self, self._recognition_epoch),
            )

            # Start recognition
            success = await self.recognition.start()
            if success:
                self.ten_env.log_info(
                    "Xfyun ASR connection started successfully"
                )
            else:
                error_msg = "Failed to start Xfyun ASR connection"
                self.ten_env.log_error(error_msg)
                await self.send_asr_error(
                    ModuleError(
                        module=MODULE_NAME_ASR,
                        code=ModuleErrorCode.NON_FATAL_ERROR.value,
                        message=error_msg,
                    ),
                )
                await self.on_disconnected(
                    code=ModuleErrorCode.NON_FATAL_ERROR.value,
                    message=error_msg,
                )
                self._schedule_reconnect()

        except Exception as e:
            self.ten_env.log_error(f"Failed to start Xfyun ASR connection: {e}")
            await self.on_error(str(e))

    @override
    async def on_open(self, epoch: int | None = None) -> None:
        """Handle callback when connection is established"""
        if not self._callback_is_current(epoch):
            return
        self.ten_env.log_info(
            "vendor_status_changed: on_open",
            category=LOG_CATEGORY_VENDOR,
        )
        # Notify reconnect manager of successful connection
        if self.reconnect_manager:
            self.reconnect_manager.mark_connection_successful()

        # Reset timeline and audio duration
        self.sent_user_audio_duration_ms_before_last_reset += (
            self.audio_timeline.get_total_user_audio_duration()
        )
        self.audio_timeline.reset()

        # Reset WPGS status variables
        self.wpgs_buffer.clear()
        self.ten_env.log_debug("Xfyun ASR WPGS state reset")
        await self.on_connected()

    @override
    async def on_result(
        self, message_data: dict, epoch: int | None = None
    ) -> None:
        """Handle recognition result callback for new API"""
        if not self._callback_is_current(epoch):
            return
        # self.ten_env.log_debug(f"Xfyun ASR result: {message_data}")
        try:
            # New API response structure
            data = message_data.get("data", {})
            seg_id = data.get("seg_id", 0)
            ls = data.get("ls", False)  # Whether this is the last frame

            # Extract Chinese recognition results
            cn_data = data.get("cn", {})
            st_data = cn_data.get("st", {})

            # Get timing information
            start_ms = st_data.get("bg", 0)  # Sentence start time, ms
            end_ms = st_data.get("ed", 0)  # Sentence end time, ms
            result_type = st_data.get(
                "type", "1"
            )  # 0=final result, 1=intermediate result

            # Extract text from recognition results
            rt_data = st_data.get("rt", [])
            result = ""
            for rt in rt_data:
                ws_data = rt.get("ws", [])
                for ws in ws_data:
                    cw_data = ws.get("cw", [])
                    for cw in cw_data:
                        result += cw.get("w", "")

            # Determine if this is a final result
            is_final = result_type == "0"  # Type 0 means final result

            # Calculate duration
            duration_ms = end_ms - start_ms if end_ms > start_ms else 0

            self.ten_env.log_debug(
                f"Xfyun ASR result: {result}, type: {result_type}, is_final: {is_final}, seg_id: {seg_id}",
                category=LOG_CATEGORY_TRANSCRIPTS,
            )

            # If no valid timestamps, use timeline to estimate
            actual_start_ms = int(
                self.audio_timeline.get_audio_duration_before_time(start_ms)
                + self.sent_user_audio_duration_ms_before_last_reset
            )

            # Process ASR result
            if self.config is not None:
                await self._handle_asr_result(
                    text=result,
                    final=is_final,
                    start_ms=actual_start_ms,
                    duration_ms=duration_ms,
                    language=self.config.result_language_for_message(
                        message_data
                    ),
                )
            else:
                self.ten_env.log_error(
                    "Cannot handle ASR result: config is None"
                )

            # If this is the last frame, close connection
            if ls and self.recognition and self._callback_is_current(epoch):
                await self.recognition.close()

        except Exception as e:
            self.ten_env.log_error(f"Error processing Xfyun ASR result: {e}")

    @override
    async def on_error(
        self,
        error_msg: str,
        error_code: int | None = None,
        epoch: int | None = None,
    ) -> None:
        """Handle error callback"""
        if not self._callback_is_current(epoch):
            return

        self.ten_env.log_error(
            f"vendor_error: code: {error_code}, reason: {error_msg}",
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
                code=str(error_code) if error_code else "unknown",
                message=error_msg,
            ),
        )
        if self._callback_is_current(epoch) and not self.is_connected():
            await self.on_disconnected(
                code=ModuleErrorCode.NON_FATAL_ERROR.value,
                message=error_msg,
                vendor_info=ModuleErrorVendorInfo(
                    vendor=self.vendor(),
                    code=str(error_code) if error_code else "unknown",
                    message=error_msg,
                ),
            )
            if self._callback_is_current(epoch):
                self._schedule_reconnect()

    @override
    async def on_close(self, epoch: int | None = None) -> None:
        """Handle callback when connection is closed"""
        if not self._callback_is_current(epoch):
            return
        self.ten_env.log_info(
            "vendor_status_changed: on_close",
            category=LOG_CATEGORY_VENDOR,
        )

        # Clear WPGS status variables
        self.wpgs_buffer.clear()
        await self.on_disconnected(code=0, message="closed")

        if self._callback_is_current(epoch):
            self.ten_env.log_warn(
                "Xfyun ASR connection closed unexpectedly. Reconnecting..."
            )
            self._schedule_reconnect()

    def _callback_is_current(self, epoch: int | None) -> bool:
        return (
            not self.stopped
            and not self._init_failed
            and (epoch is None or epoch == self._recognition_epoch)
        )

    def _schedule_reconnect(self) -> None:
        if self.stopped or self._init_failed or self.reconnect_manager is None:
            return
        if self._reconnect_task is not None and not self._reconnect_task.done():
            return
        self._reconnect_task = asyncio.create_task(self._reconnect_loop())

    async def _reconnect_loop(self) -> None:
        try:
            while not self.stopped and not self._init_failed:
                await self._handle_reconnect()
                if self.is_connected():
                    return
                if not self.reconnect_manager.can_retry():
                    self._init_failed = True
                    await self.send_asr_error(
                        ModuleError(
                            module=MODULE_NAME_ASR,
                            code=ModuleErrorCode.FATAL_ERROR.value,
                            message="Xfyun ASR reconnection attempts exhausted",
                        )
                    )
                    return
        finally:
            if self._reconnect_task is asyncio.current_task():
                self._reconnect_task = None

    async def _cancel_reconnect_task(self) -> None:
        task = self._reconnect_task
        if task is None or task is asyncio.current_task():
            return
        self._reconnect_task = None
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    @override
    async def finalize(self, session_id: str | None) -> None:
        """Finalize recognition"""
        assert self.config is not None

        self.last_finalize_timestamp = int(datetime.now().timestamp() * 1000)
        self.ten_env.log_debug(
            f"Xfyun ASR finalize start at {self.last_finalize_timestamp}"
        )

        await self._handle_finalize_disconnect()

    async def _handle_asr_result(
        self,
        text: str,
        final: bool,
        start_ms: int = 0,
        duration_ms: int = 0,
        language: str = "",
    ):
        """Process ASR recognition result"""
        assert self.config is not None

        if final:
            await self._finalize_end()

        asr_result = ASRResult(
            text=text,
            final=final,
            start_ms=start_ms,
            duration_ms=duration_ms,
            language=language,
            words=[],
        )

        await self.send_asr_result(asr_result)

    async def _handle_finalize_disconnect(self):
        """Handle disconnect mode finalization"""
        if self.recognition:
            await self.recognition.stop()
            self.ten_env.log_debug("Xfyun ASR finalize disconnect completed")

    async def _handle_reconnect(self):
        """Handle reconnection"""
        if not self.reconnect_manager:
            self.ten_env.log_error("ReconnectManager not initialized")
            return

        # Check if retry is still possible
        if not self.reconnect_manager.can_retry():
            self.ten_env.log_warn("No more reconnection attempts allowed")
            await self.send_asr_error(
                ModuleError(
                    module=MODULE_NAME_ASR,
                    code=ModuleErrorCode.NON_FATAL_ERROR.value,
                    message="No more reconnection attempts allowed",
                )
            )
            return

        # Attempt reconnection
        success = await self.reconnect_manager.handle_reconnect(
            connection_func=self.start_connection,
            error_handler=self.send_asr_error,
        )

        if success:
            self.ten_env.log_debug(
                "Reconnection attempt initiated successfully"
            )
        else:
            info = self.reconnect_manager.get_attempts_info()
            self.ten_env.log_debug(
                f"Reconnection attempt failed. Status: {info}"
            )

    async def _finalize_end(self) -> None:
        """Handle finalization end logic"""
        if self.last_finalize_timestamp != 0:
            timestamp = int(datetime.now().timestamp() * 1000)
            latency = timestamp - self.last_finalize_timestamp
            self.ten_env.log_debug(
                f"Xfyun ASR finalize end at {timestamp}, latency: {latency}ms"
            )
            self.last_finalize_timestamp = 0
            await self.send_asr_finalize_end()

    async def stop_connection(self) -> None:
        """Stop ASR connection"""
        await self._cancel_reconnect_task()
        self._recognition_epoch += 1
        try:
            recognition = self.recognition
            self.recognition = None
            if recognition is not None:
                recognition.callback = None
                await recognition.close()
            self.ten_env.log_info("Xfyun ASR connection stopped")

        except Exception as e:
            self.ten_env.log_error(f"Error stopping Xfyun ASR connection: {e}")

    @override
    def is_connected(self) -> bool:
        """Check connection status"""
        is_connected: bool = (
            self.recognition is not None and self.recognition.is_connected()
        )
        return is_connected

    @override
    def buffer_strategy(self) -> ASRBufferConfig:
        return ASRBufferConfigModeKeep(byte_limit=1024 * 1024 * 10)

    @override
    def input_audio_sample_rate(self) -> int:
        """Input audio sample rate"""
        assert self.config is not None
        return self.config.samplerate

    @override
    async def send_audio(
        self, frame: AudioFrame, session_id: str | None
    ) -> bool:
        """Send audio data"""
        assert self.config is not None

        if not self.recognition:
            return False

        try:
            buf = frame.lock_buf()
            audio_data = bytes(buf)

            # Dump audio data
            if self.audio_dumper:
                await self.audio_dumper.push_bytes(audio_data)

            # Send audio data to recognition service (which handles buffering and timeline internally)
            await self.recognition.send_audio_frame(audio_data)

            frame.unlock_buf(buf)
            return True

        except Exception as e:
            self.ten_env.log_error(f"Error sending audio to Xfyun ASR: {e}")
            frame.unlock_buf(buf)
            return False
