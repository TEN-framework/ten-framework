import copy
import os
import asyncio
import json
from datetime import datetime
from typing import Any
from uuid import uuid4

from typing_extensions import override

from ten_ai_base.asr import (
    ASRBufferConfig,
    ASRBufferConfigModeKeep,
    ASRResult,
    AsyncASRBaseExtension,
)
from ten_ai_base.struct import ASRWord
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

from .config import YoobASRConfig
from .const import (
    AUDIO_BUFFER_BYTE_LIMIT,
    DUMP_FILE_NAME,
    FATAL_ERROR_CODES,
    FATAL_HTTP_STATUS,
    MODULE_NAME_ASR,
)
from .recognition import (
    YoobASRError,
    YoobASRRecognition,
    YoobASRRecognitionCallback,
)
from .reconnect_manager import ReconnectManager


def _is_fatal(code: str | None) -> bool:
    if code is None:
        return False
    if code in FATAL_ERROR_CODES:
        return True
    return code.isdigit() and int(code) in FATAL_HTTP_STATUS


class _ConnectionCallbacks(YoobASRRecognitionCallback):
    """Forwards one connection's callbacks while it is the current one.

    Each connection gets the epoch it was created in; a late callback from a
    replaced or stopped connection is dropped.
    """

    def __init__(self, extension: "YoobASRExtension", epoch: int):
        self.extension = extension
        self.epoch = epoch

    def _current(self) -> bool:
        return self.epoch == self.extension.connection_epoch

    async def on_open(self):
        if self._current():
            await self.extension.on_open()

    async def on_partial(self, message_data: dict[str, Any]):
        if self._current():
            await self.extension.on_partial(message_data)

    async def on_final(self, message_data: dict[str, Any]):
        if self._current():
            await self.extension.on_final(message_data)

    async def on_error(self, error_msg: str, error_code: str | None = None):
        if self._current():
            await self.extension.on_error(error_msg, error_code)

    async def on_close(self):
        if self._current():
            await self.extension.on_close()


class YoobASRExtension(AsyncASRBaseExtension):
    def __init__(self, name: str):
        super().__init__(name)
        self.recognition: YoobASRRecognition | None = None
        self.config: YoobASRConfig | None = None
        self.audio_dumper: Dumper | None = None
        self.sent_user_audio_duration_ms_before_last_reset = 0
        self.reconnect_manager: ReconnectManager | None = None
        self.connection_epoch = 0
        self.connection_start_timestamp = 0
        # Serializes send, finalize, stop and connection replacement on the
        # current client; never held across a network connect.
        self._client_lock = asyncio.Lock()
        self._finalize_lock = asyncio.Lock()
        self._reconnect_task: asyncio.Task | None = None
        self._swapping = False
        self._stop_requested = False
        self._fatal_error = False
        self._init_failed = False
        # A finalize came while disconnected: end the utterance once the
        # buffered audio has gone out on the next connection.
        self._end_after_reconnect = False

    @override
    async def on_deinit(self, ten_env: AsyncTenEnv) -> None:
        await super().on_deinit(ten_env)
        if self.audio_dumper:
            await self.audio_dumper.stop()
            self.audio_dumper = None

    @override
    def vendor(self) -> str:
        return "yoob"

    @override
    def vendor_metadata(self) -> dict[str, Any]:
        if self.config is None:
            return {}
        params = self.config.params
        return {
            "key": params.get("api_key", ""),
            "url": params.get("base_url", ""),
            "model": params.get("model", ""),
            "language": self.config.api_language,
        }

    @override
    async def on_init(self, ten_env: AsyncTenEnv) -> None:
        await super().on_init(ten_env)
        config_json, _ = await ten_env.get_property_to_json("")
        try:
            self.config = YoobASRConfig.model_validate_json(config_json)
            self.config.apply_defaults()
            self.config.validate_config()
            ten_env.log_info(
                f"config: {self.config.to_json(sensitive_handling=True)}",
                category=LOG_CATEGORY_KEY_POINT,
            )
            self.reconnect_manager = ReconnectManager(
                logger=ten_env, max_attempts=self.config.reconnect_max_attempts
            )
            if self.config.dump:
                dump_file_path = os.path.join(
                    self.config.dump_path, DUMP_FILE_NAME
                )
                self.audio_dumper = Dumper(dump_file_path)
                await self.audio_dumper.start()
        except Exception as e:
            ten_env.log_error(f"Invalid Yoob ASR config: {e}")
            self._init_failed = True
            self.config = None
            await self.send_asr_error(
                ModuleError(
                    module=MODULE_NAME_ASR,
                    code=ModuleErrorCode.FATAL_ERROR.value,
                    message=str(e),
                ),
            )

    # ---- connection ----

    @override
    async def start_connection(self, *, _propagate_error: bool = False) -> None:
        if self._init_failed or self._fatal_error or self.config is None:
            # A fatal error was already reported for this cause.
            await self.on_disconnected(
                code=ModuleErrorCode.FATAL_ERROR.value,
                message="Connection disabled after a fatal error",
            )
            return
        self._stop_requested = False
        try:
            await self._connect_recognition()
        except Exception as e:
            code = self._error_code(e)
            fatal = _is_fatal(code)
            self.ten_env.log_error(
                f"vendor_error: failed to start Yoob STT connection: {e}",
                category=LOG_CATEGORY_VENDOR,
            )
            error = ModuleError(
                module=MODULE_NAME_ASR,
                code=(
                    ModuleErrorCode.FATAL_ERROR.value
                    if fatal
                    else ModuleErrorCode.NON_FATAL_ERROR.value
                ),
                message=str(e),
            )
            vendor_info = ModuleErrorVendorInfo(
                vendor=self.vendor(),
                code=code or "connect_failed",
                message=str(e),
            )
            if fatal:
                self._fatal_error = True
            await self.send_asr_error(error, vendor_info)
            await self.on_disconnected(
                code=error.code, message=error.message, vendor_info=vendor_info
            )
            if fatal:
                return
            if _propagate_error:
                raise
            self._schedule_reconnect()

    async def _connect_recognition(self) -> None:
        assert self.config is not None
        # Retire the old client: no audio goes to it from here on, and its
        # late callbacks carry a stale epoch.
        async with self._client_lock:
            self._swapping = True
            self.connection_epoch += 1
            epoch = self.connection_epoch
            old, self.recognition = self.recognition, None
        try:
            if old is not None:
                await old.close()
            self.connection_start_timestamp = int(
                datetime.now().timestamp() * 1000
            )
            recognition = YoobASRRecognition(
                api_key=self.config.params.get("api_key", ""),
                audio_timeline=self.audio_timeline,
                ten_env=self.ten_env,
                config=self.config.params,
                language=self.config.api_language,
                callback=_ConnectionCallbacks(self, epoch),
            )
            self.recognition = recognition
        finally:
            self._swapping = False
        try:
            # Not connected until the server's `ready`; the base class
            # buffers audio until then.
            await recognition.start(timeout=10)
        except Exception:
            if self.recognition is recognition:
                self.recognition = None
            raise

    @staticmethod
    def _error_code(error: Exception) -> str | None:
        if isinstance(error, YoobASRError):
            return error.code
        status_code = getattr(error, "status_code", None)
        if isinstance(status_code, int):
            return str(status_code)
        return None

    @override
    async def stop_connection(self) -> None:
        self._stop_requested = True
        task, self._reconnect_task = self._reconnect_task, None
        if (
            task is not None
            and not task.done()
            and task is not asyncio.current_task()
        ):
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass
        async with self._client_lock:
            self.connection_epoch += 1
            recognition, self.recognition = self.recognition, None
        if recognition is not None:
            await recognition.close()

    @override
    def is_connected(self) -> bool:
        return (
            not self._swapping
            and self.recognition is not None
            and self.recognition.is_connected()
        )

    # ---- reconnect ----

    def _schedule_reconnect(self) -> None:
        if self._stop_requested or self._fatal_error or self.stopped:
            return
        if self._reconnect_task is not None and not self._reconnect_task.done():
            return
        self._reconnect_task = asyncio.create_task(self._reconnect_loop())

    async def _reconnect_once(self) -> None:
        # Through the public hook, so the base class reports CONNECTING for
        # every attempt; failures propagate to the retry budget.
        if self._stop_requested or self._fatal_error:
            return
        await self.start_connection(_propagate_error=True)

    async def _reconnect_loop(self) -> None:
        if not self.reconnect_manager:
            self.ten_env.log_error("ReconnectManager not initialized")
            return
        while (
            not self._stop_requested
            and not self._fatal_error
            and self.reconnect_manager.can_retry()
        ):
            # Each failed attempt is reported by start_connection itself.
            if await self.reconnect_manager.handle_reconnect(
                connection_func=self._reconnect_once,
            ):
                return
        if not self._stop_requested and not self._fatal_error:
            self._fatal_error = True
            await self.send_asr_error(
                ModuleError(
                    module=MODULE_NAME_ASR,
                    code=ModuleErrorCode.FATAL_ERROR.value,
                    message="Yoob STT: no more reconnection attempts allowed",
                ),
                ModuleErrorVendorInfo(
                    vendor=self.vendor(),
                    code="reconnect_exhausted",
                    message="no more reconnection attempts allowed",
                ),
            )

    # ---- audio ----

    @override
    def buffer_strategy(self) -> ASRBufferConfig:
        return ASRBufferConfigModeKeep(byte_limit=AUDIO_BUFFER_BYTE_LIMIT)

    @override
    def input_audio_sample_rate(self) -> int:
        assert self.config is not None
        return int(self.config.params.get("sample_rate", 16000))

    @override
    async def send_audio(
        self, frame: AudioFrame, _session_id: str | None
    ) -> bool:
        buf = frame.lock_buf()
        try:
            audio_data = bytes(buf)
        finally:
            frame.unlock_buf(buf)
        try:
            async with self._client_lock:
                recognition = self.recognition
                if (
                    self._swapping
                    or recognition is None
                    or not recognition.is_connected()
                ):
                    return False
                await recognition.send_audio_frame(audio_data)
        except Exception as e:
            self.ten_env.log_error(
                f"vendor_error: sending audio to Yoob STT failed: {e}",
                category=LOG_CATEGORY_VENDOR,
            )
            return False
        if self.audio_dumper:
            await self.audio_dumper.push_bytes(audio_data)
        return True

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

    # ---- finalize ----

    @override
    async def finalize(self, _session_id: str | None) -> None:
        assert self.config is not None
        # The base class keeps one finalize_id; keep this request's own.
        finalize_id = self.finalize_id
        async with self._finalize_lock:
            try:
                await self._finalize_utterance()
            except asyncio.CancelledError:
                self.ten_env.log_warn(
                    "asr_finalize: cancelled.",
                    category=LOG_CATEGORY_KEY_POINT,
                )
                raise
            except Exception as e:
                self.ten_env.log_error(f"asr_finalize: {e}")
            finally:
                self.finalize_id = finalize_id
                await self.send_asr_finalize_end()

    async def _finalize_utterance(self) -> None:
        assert self.config is not None
        async with self._client_lock:
            recognition = self.recognition
            connected = (
                not self._swapping
                and recognition is not None
                and recognition.is_connected()
            )
            if not connected:
                self.ten_env.log_warn(
                    "asr_finalize: service not connected; the utterance "
                    "ends after the buffered audio on reconnect.",
                    category=LOG_CATEGORY_KEY_POINT,
                )
                self._end_after_reconnect = True
                return
            # Without speech since the last final there is nothing to wait for.
            had_speech = recognition.utterance_open
            await recognition.end_utterance()
        if had_speech and not await recognition.wait_for_final(
            self.config.finalize_timeout_ms
        ):
            self.ten_env.log_warn(
                "asr_finalize: no final within "
                f"{self.config.finalize_timeout_ms} ms",
                category=LOG_CATEGORY_KEY_POINT,
            )

    # ---- connection callbacks (current connection only) ----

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
        await self.on_connected()
        if self.reconnect_manager:
            self.reconnect_manager.mark_connection_successful()
        # Result times restart at 0 on a new socket.
        self.sent_user_audio_duration_ms_before_last_reset += (
            self.audio_timeline.get_total_user_audio_duration()
        )
        self.audio_timeline.reset()
        await self._flush_buffered_audio_frames()
        if self._end_after_reconnect:
            self._end_after_reconnect = False
            async with self._client_lock:
                recognition = self.recognition
                if recognition is not None and recognition.is_connected():
                    try:
                        await recognition.end_utterance()
                    except Exception as e:
                        self.ten_env.log_warn(
                            f"end after reconnect failed: {e}"
                        )

    def _actual_ms(self, seconds: float) -> int:
        return int(
            self.audio_timeline.get_audio_duration_before_time(
                int(seconds * 1000)
            )
            + self.sent_user_audio_duration_ms_before_last_reset
        )

    async def _emit_asr_result(
        self, message_data: dict[str, Any], final: bool
    ) -> None:
        assert self.config is not None
        text = str(message_data.get("text") or "").strip()
        if not text:
            return
        start_s = max(0.0, float(message_data.get("start") or 0.0))
        end_s = max(start_s, float(message_data.get("end") or start_s))
        base_metadata = (
            copy.deepcopy(self.metadata) if self.metadata is not None else {}
        )
        session_id = base_metadata.pop("session_id", None)
        metadata: dict[str, Any] = {}
        if session_id is not None:
            metadata["session_id"] = session_id
        asr_info = {
            **base_metadata,
            "vendor": self.vendor(),
            "model": self.config.params.get("model"),
        }
        if message_data.get("utt") is not None:
            asr_info["utterance"] = message_data.get("utt")
        metadata["asr_info"] = asr_info
        words = []
        # Words arrive as [text, start_s, end_s].
        for word in message_data.get("words") or []:
            if not isinstance(word, (list, tuple)) or len(word) < 3:
                continue
            word_start = max(0.0, float(word[1] or 0.0))
            word_end = max(word_start, float(word[2] or word_start))
            words.append(
                ASRWord(
                    word=str(word[0]),
                    start_ms=self._actual_ms(word_start),
                    duration_ms=int((word_end - word_start) * 1000),
                    stable=final,
                )
            )
        asr_result = ASRResult(
            id=str(uuid4()),
            text=text,
            final=final,
            start_ms=self._actual_ms(start_s),
            duration_ms=int((end_s - start_s) * 1000),
            language=self.config.normalized_language,
            words=words,
            metadata=metadata,
        )
        await self.send_asr_result(asr_result)

    async def on_partial(self, message_data: dict[str, Any]) -> None:
        assert self.config is not None
        if not self.config.params.get("interim_results", True):
            return
        await self._emit_asr_result(message_data, final=False)

    async def on_final(self, message_data: dict[str, Any]) -> None:
        await self._emit_asr_result(message_data, final=True)

    async def on_error(
        self, error_msg: str, error_code: str | None = None
    ) -> None:
        self.ten_env.log_error(
            f"vendor_error: code: {error_code}, reason: {error_msg}",
            category=LOG_CATEGORY_VENDOR,
        )
        fatal = _is_fatal(error_code)
        if fatal:
            self._fatal_error = True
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
                code=str(error_code) if error_code else "unknown",
                message=error_msg,
            ),
        )

    async def on_close(self) -> None:
        # Only the current connection gets here: replaced and stopped ones
        # carry a stale epoch.
        self.ten_env.log_info(
            "vendor_status_changed: on_close", category=LOG_CATEGORY_VENDOR
        )
        self.recognition = None
        await self.on_disconnected(message="Yoob STT session closed")
        self._schedule_reconnect()
