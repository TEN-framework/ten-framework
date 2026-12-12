#
# This file is part of TEN Framework, an open source project.
# Licensed under the Apache License, Version 2.0.
# See the LICENSE file for more information.
#
"""Spero streaming ASR extension for TEN Framework."""

from __future__ import annotations

import asyncio
import copy
import json
import os
from datetime import datetime
from typing import Any
from uuid import uuid4

from ten_ai_base.asr import (
    ASRBufferConfig,
    ASRBufferConfigModeKeep,
    ASRResult,
    AsyncASRBaseExtension,
)
from ten_ai_base.const import (
    LOG_CATEGORY_KEY_POINT,
    LOG_CATEGORY_VENDOR,
)
from ten_ai_base.dumper import Dumper
from ten_ai_base.message import (
    ModuleError,
    ModuleErrorCode,
    ModuleErrorVendorInfo,
)
from ten_runtime import AsyncTenEnv, AudioFrame
from typing_extensions import override

from .config import SperoASRConfig
from .const import (
    AUDIO_BUFFER_BYTE_LIMIT,
    DUMP_FILE_NAME,
    FATAL_CLOSE_CODES,
    FATAL_HTTP_CODES,
    MODULE_NAME_ASR,
    RECONNECT_MAX_ATTEMPTS,
    SPERO_CHANNELS,
    SPERO_SAMPLE_RATE,
)
from .recognition import (
    SperoASRConnectionError,
    SperoASRRecognition,
    SperoASRRecognitionCallback,
)
from .reconnect_manager import ReconnectManager


class SperoASRExtension(AsyncASRBaseExtension, SperoASRRecognitionCallback):
    """TEN ASR extension backed by Spero's streaming WebSocket STT API."""

    def __init__(self, name: str):
        super().__init__(name)
        self.recognition: SperoASRRecognition | None = None
        self.config: SperoASRConfig | None = None
        self.audio_dumper: Dumper | None = None
        self.sent_user_audio_duration_ms_before_last_reset: int = 0
        self.last_finalize_timestamp: int = 0
        self.reconnect_manager: ReconnectManager | None = None
        self._stop_requested: bool = False
        self._init_failed: bool = False
        self.connection_start_timestamp: int = 0
        self._current_turn_start_ms: int = 0

    @override
    def vendor(self) -> str:
        return "spero"

    @override
    async def on_init(self, ten_env: AsyncTenEnv) -> None:
        await super().on_init(ten_env)
        self.reconnect_manager = ReconnectManager(
            logger=ten_env, max_attempts=RECONNECT_MAX_ATTEMPTS
        )
        config_json, _ = await ten_env.get_property_to_json("")
        try:
            self.config = SperoASRConfig.model_validate_json(config_json)
            self.config.apply_defaults()
            self.config.validate_config()
            ten_env.log_info(
                f"config: {self.config.to_json(sensitive_handling=True)}",
                category=LOG_CATEGORY_KEY_POINT,
            )
            if self.config.dump:
                dump_file_path = os.path.join(
                    self.config.dump_path, DUMP_FILE_NAME
                )
                self.audio_dumper = Dumper(dump_file_path)
                await self.audio_dumper.start()
        except Exception as exc:
            ten_env.log_error(f"Invalid Spero ASR config: {exc}")
            self._init_failed = True
            self.config = SperoASRConfig.model_validate_json("{}")
            self.config.apply_defaults()
            await self.send_asr_error(
                ModuleError(
                    module=MODULE_NAME_ASR,
                    code=ModuleErrorCode.FATAL_ERROR.value,
                    message=str(exc),
                )
            )

    @override
    async def on_deinit(self, ten_env: AsyncTenEnv) -> None:
        await self.stop_connection()
        await super().on_deinit(ten_env)
        if self.audio_dumper:
            await self.audio_dumper.stop()
            self.audio_dumper = None

    @override
    async def start_connection(self) -> None:
        if self._init_failed:
            return
        assert self.config is not None

        headers = self.config.get_headers()
        if "Authorization" not in headers:
            await self.send_asr_error(
                ModuleError(
                    module=MODULE_NAME_ASR,
                    code=ModuleErrorCode.FATAL_ERROR.value,
                    message="Spero API key is required but missing or empty",
                )
            )
            return

        self._stop_requested = False
        try:
            await self._connect_recognition()
        except Exception as exc:
            status_code = self._extract_error_code(exc)
            fatal = self._is_fatal_error_code(status_code)
            self.ten_env.log_error(
                f"Failed to start Spero STT connection: {exc}"
            )
            await self.send_asr_error(
                ModuleError(
                    module=MODULE_NAME_ASR,
                    code=(
                        ModuleErrorCode.FATAL_ERROR.value
                        if fatal
                        else ModuleErrorCode.NON_FATAL_ERROR.value
                    ),
                    message=str(exc),
                ),
                ModuleErrorVendorInfo(
                    vendor=self.vendor(),
                    code=(
                        str(status_code)
                        if status_code is not None
                        else "connect_failed"
                    ),
                    message=str(exc),
                ),
            )
            if not fatal:
                await self._handle_reconnect()

    async def _connect_recognition(self) -> None:
        assert self.config is not None
        if self.is_connected():
            await self.stop_connection()
        self.connection_start_timestamp = int(datetime.now().timestamp() * 1000)
        self._current_turn_start_ms = 0
        self.recognition = SperoASRRecognition(
            config=self.config,
            audio_timeline=self.audio_timeline,
            ten_env=self.ten_env,
            callback=self,
        )
        await self.recognition.start(timeout=10)

    @staticmethod
    def _extract_error_code(error: Exception) -> int | None:
        if isinstance(error, SperoASRConnectionError):
            return error.status_code
        status_code = getattr(error, "status_code", None)
        if isinstance(status_code, int):
            return status_code
        response = getattr(error, "response", None)
        status_code = getattr(response, "status_code", None)
        if isinstance(status_code, int):
            return status_code
        return None

    @staticmethod
    def _is_fatal_error_code(error_code: int | str | None) -> bool:
        if isinstance(error_code, int):
            return (
                error_code in FATAL_HTTP_CODES
                or error_code in FATAL_CLOSE_CODES
            )
        if isinstance(error_code, str) and error_code.isdigit():
            code_int = int(error_code)
            return code_int in FATAL_HTTP_CODES or code_int in FATAL_CLOSE_CODES
        return False

    @override
    async def finalize(self, _session_id: str | None) -> None:
        assert self.config is not None
        self.last_finalize_timestamp = int(datetime.now().timestamp() * 1000)
        recognition = self.recognition
        if recognition is None or not recognition.is_connected():
            self.ten_env.log_warn(
                "asr_finalize: service not connected.",
                category=LOG_CATEGORY_KEY_POINT,
            )
            await self._finalize_end()
            return

        try:
            await recognition.send_flush()
            await recognition.wait_for_flush(self.config.finalize_timeout_ms)
        except asyncio.CancelledError:
            self.ten_env.log_warn(
                "asr_finalize: wait for final transcript was cancelled.",
                category=LOG_CATEGORY_KEY_POINT,
            )
        finally:
            await self._finalize_end()

    async def _finalize_end(self) -> None:
        if self.last_finalize_timestamp != 0:
            self.last_finalize_timestamp = 0
            await self.send_asr_finalize_end()

    @override
    async def stop_connection(self) -> None:
        self._stop_requested = True
        if self.recognition:
            await self.recognition.close()
            self.recognition = None

    @override
    def is_connected(self) -> bool:
        return self.recognition is not None and self.recognition.is_connected()

    @override
    def buffer_strategy(self) -> ASRBufferConfig:
        return ASRBufferConfigModeKeep(byte_limit=AUDIO_BUFFER_BYTE_LIMIT)

    @override
    def input_audio_sample_rate(self) -> int:
        if self.config and self.config.params:
            return int(self.config.params.get("sample_rate", SPERO_SAMPLE_RATE))
        return SPERO_SAMPLE_RATE

    @override
    def input_audio_channels(self) -> int:
        return SPERO_CHANNELS

    @override
    def input_audio_sample_width(self) -> int:
        return 2

    @override
    async def send_audio(
        self, frame: AudioFrame, _session_id: str | None
    ) -> bool:
        if self.recognition is None or not self.is_connected():
            return False
        buf = None
        try:
            buf = frame.lock_buf()
            audio_data = bytes(buf)
            frame.unlock_buf(buf)
            buf = None
            if self.audio_dumper:
                await self.audio_dumper.push_bytes(audio_data)
            await self.recognition.send_audio_frame(audio_data)
            return True
        except Exception as exc:
            self.ten_env.log_error(f"Error sending audio to Spero STT: {exc}")
            if buf is not None:
                try:
                    frame.unlock_buf(buf)
                except Exception:
                    pass
            return False

    @override
    async def on_open(self) -> None:
        connection_delay_ms = (
            int(datetime.now().timestamp() * 1000)
            - self.connection_start_timestamp
        )
        self.ten_env.log_info(
            "vendor_status_changed: on_open",
            category=LOG_CATEGORY_VENDOR,
        )
        await self.send_connect_delay_metrics(connection_delay_ms)
        if self.reconnect_manager:
            self.reconnect_manager.mark_connection_successful()
        self.sent_user_audio_duration_ms_before_last_reset += (
            self.audio_timeline.get_total_user_audio_duration()
        )
        self.audio_timeline.reset()
        self._current_turn_start_ms = 0
        await self._flush_buffered_audio_frames()

    async def _flush_buffered_audio_frames(self) -> None:
        while True:
            try:
                buffered_frame = self.buffered_frames.get_nowait()
            except asyncio.QueueEmpty:
                self.buffered_frames_size = 0
                return

            metadata, _ = buffered_frame.get_property_to_json("metadata")
            if metadata:
                try:
                    metadata_json = copy.deepcopy(json.loads(metadata))
                    self.metadata = metadata_json
                    self.session_id = metadata_json.get(
                        "session_id", self.session_id
                    )
                except Exception:
                    pass

            await self.send_audio(buffered_frame, self.session_id)

    async def _emit_asr_result(
        self, message_data: dict[str, Any], *, final: bool
    ) -> None:
        assert self.config is not None
        text = str(message_data.get("text", "") or "")
        if not text:
            return

        audio_s = float(message_data.get("audio_s", 0.0) or 0.0)
        duration_ms = max(0, int(round(audio_s * 1000)))

        if final and message_data.get("total_audio_s") is not None:
            total_audio_ms = max(
                0, int(round(float(message_data["total_audio_s"]) * 1000))
            )
            raw_start_ms = max(0, total_audio_ms - duration_ms)
            self._current_turn_start_ms = total_audio_ms
        else:
            raw_start_ms = self._current_turn_start_ms
            if final:
                self._current_turn_start_ms += duration_ms

        actual_start_ms = int(
            self.audio_timeline.get_audio_duration_before_time(raw_start_ms)
            + self.sent_user_audio_duration_ms_before_last_reset
        )

        base_metadata = (
            copy.deepcopy(self.metadata) if self.metadata is not None else {}
        )
        session_id = base_metadata.pop("session_id", None)
        metadata: dict[str, Any] = {}
        if session_id is not None:
            metadata["session_id"] = session_id

        asr_info: dict[str, Any] = {
            **base_metadata,
            "vendor": self.vendor(),
            "model": self.config.params.get("model", ""),
        }
        if "turn_id" in message_data:
            asr_info["turn_id"] = message_data["turn_id"]
        if "latency_ms" in message_data:
            asr_info["latency_ms"] = message_data["latency_ms"]
        if "stable" in message_data:
            asr_info["stable"] = message_data["stable"]
        metadata["asr_info"] = asr_info

        detected_lang = str(message_data.get("language") or "").strip()
        language = detected_lang or self.config.normalized_language

        asr_result = ASRResult(
            id=str(uuid4()),
            text=text,
            final=final,
            start_ms=actual_start_ms,
            duration_ms=duration_ms,
            language=language,
            words=[],
            metadata=metadata,
        )
        await self.send_asr_result(asr_result)

    @override
    async def on_partial_result(self, message_data: dict[str, Any]) -> None:
        await self._emit_asr_result(message_data, final=False)

    @override
    async def on_final_result(self, message_data: dict[str, Any]) -> None:
        await self._emit_asr_result(message_data, final=True)

    @override
    async def on_usage(self, message_data: dict[str, Any]) -> None:
        self.ten_env.log_debug(
            f"Spero STT usage: {message_data}",
            category=LOG_CATEGORY_VENDOR,
        )

    @override
    async def on_session_summary(self, message_data: dict[str, Any]) -> None:
        self.ten_env.log_info(
            f"Spero STT session_summary: {message_data}",
            category=LOG_CATEGORY_VENDOR,
        )

    @override
    async def on_error(
        self, error_msg: str, error_code: int | str | None = None
    ) -> None:
        self.ten_env.log_error(
            f"vendor_error: code: {error_code}, reason: {error_msg}",
            category=LOG_CATEGORY_VENDOR,
        )
        fatal = self._is_fatal_error_code(error_code)
        if fatal:
            self._stop_requested = True
        await self.send_asr_error(
            ModuleError(
                module=MODULE_NAME_ASR,
                code=(
                    ModuleErrorCode.FATAL_ERROR.value
                    if fatal
                    else ModuleErrorCode.NON_FATAL_ERROR.value
                ),
                message=error_msg,
            ),
            ModuleErrorVendorInfo(
                vendor=self.vendor(),
                code=str(error_code) if error_code is not None else "unknown",
                message=error_msg,
            ),
        )

    @override
    async def on_close(
        self, close_code: int | None = None, reason: str = ""
    ) -> None:
        self.ten_env.log_info(
            f"vendor_status_changed: on_close (code={close_code})"
        )
        self.recognition = None
        if self._stop_requested:
            return

        if close_code in FATAL_CLOSE_CODES:
            self._stop_requested = True
            message = reason or f"Spero STT closed with code {close_code}"
            await self.send_asr_error(
                ModuleError(
                    module=MODULE_NAME_ASR,
                    code=ModuleErrorCode.FATAL_ERROR.value,
                    message=message,
                ),
                ModuleErrorVendorInfo(
                    vendor=self.vendor(),
                    code=str(close_code),
                    message=message,
                ),
            )
            return

        await self._handle_reconnect()

    async def _handle_reconnect(self) -> None:
        if not self.reconnect_manager:
            self.ten_env.log_error("ReconnectManager not initialized")
            return
        while not self._stop_requested and self.reconnect_manager.can_retry():
            success = await self.reconnect_manager.handle_reconnect(
                connection_func=self._connect_recognition,
                error_handler=self.send_asr_error,
                vendor_name=self.vendor(),
                vendor_code="connect_failed",
            )
            if success:
                self.ten_env.log_debug(
                    "Reconnection attempt initiated successfully"
                )
                return

            info = self.reconnect_manager.get_attempts_info()
            self.ten_env.log_debug(
                f"Reconnection attempt failed. Status: {info}"
            )
