#
# This file is part of TEN Framework, an open source project.
# Licensed under the Apache License, Version 2.0.
# See the LICENSE file for more information.
#
"""Shisa AI realtime ASR extension.

Shisa's realtime protocol has no finalize or commit message: the server's
VAD ends an utterance (``speech_stopped``) and later sends its
``asr.final_result``. ``asr_finalize`` is therefore served by keeping the
vendor stream advancing (live audio when it flows, real-time silence when the
input is idle) until every utterance the server has opened is finalized and
no locally voiced audio is left unreported, bounded by a timeout.
"""

import array
import asyncio
import contextvars
import copy
import json
import math
import os
import sys
import time
from dataclasses import dataclass
from functools import partial
from typing import Any, Optional

from ten_ai_base.asr import (
    ASRBufferConfig,
    ASRBufferConfigModeKeep,
    AsyncASRBaseExtension,
)
from ten_ai_base.const import LOG_CATEGORY_KEY_POINT, LOG_CATEGORY_VENDOR
from ten_ai_base.dumper import Dumper
from ten_ai_base.message import (
    ModuleError,
    ModuleErrorCode,
    ModuleErrorVendorInfo,
)
from ten_ai_base.struct import ASRResult
from ten_ai_base.timeline import AudioTimeline
from ten_runtime import AsyncTenEnv, AudioFrame, Data
from typing_extensions import override
from websockets.exceptions import ConnectionClosedOK, InvalidStatus

from .config import LANGUAGE_LOCALES, ShisaASRConfig, redact_url
from .websocket import SessionRejected, ShisaASRClient, vendor_error_code

MODULE_NAME_ASR = "shisa_asr"
SAMPLE_WIDTH = 2
SILENCE_STEP_MS = 100
# Allowance for vendor end-time rounding when matching a final to its stop.
END_TOLERANCE_MS = 50
# Session-level codes caused by our own configuration or protocol use.
# Reconnecting with the same settings cannot help.
CONFIG_ERROR_CODES = {
    "invalid_config",
    "invalid_json",
    "invalid_state",
    "invalid_audio",
    "invalid_message_type",
}
# Access, plan and funding failures. Shisa documents these as "do not
# retry", whatever the HTTP status (free_allowance_exhausted is a 429).
ACCESS_ERROR_CODES = {
    "invalid_api_key",
    "insufficient_balance",
    "free_allowance_exhausted",
    "model_not_in_plan",
    "model_access_denied",
    "service_access_denied",
    "ws_origin_denied",
}
UTTERANCE_FAILURE_CODES = {
    "finalization_timeout",
    "finalization_cancelled",
    "finalization_failed",
}
AUTH_STATUSES = {401, 403}


@dataclass
class Utterance:
    start_ms: int
    stopped_end_ms: int | None = None
    final_end_ms: int = -1
    # The latest final was a complete (non-continuation) utterance final.
    whole_final: bool = False
    done: bool = False


class ShisaASRExtension(AsyncASRBaseExtension):
    """Stream PCM16 to Shisa realtime ASR and publish TEN ASR results."""

    # Exponential reconnect backoff; transient failures retry indefinitely.
    reconnect_base_delay = 0.5
    reconnect_max_delay = 30.0

    def __init__(self, name: str):
        super().__init__(name)
        self.config: ShisaASRConfig | None = None
        self.client: ShisaASRClient | None = None
        self.audio_dumper: Dumper | None = None
        self.auto_connect = True
        # Lock order: lifecycle -> audio. Results take only the audio lock.
        self._lifecycle_lock = asyncio.Lock()
        self._audio_lock = asyncio.Lock()
        self._dump_lock = asyncio.Lock()
        self._finalize_lock = asyncio.Lock()
        self._finalize_context: contextvars.ContextVar[
            dict[str, Any] | None
        ] = contextvars.ContextVar("shisa_finalize_context", default=None)
        self._generation = 0
        self._opening = False
        self._connection_stopping = False
        self._session_fatal = False
        self._error_reported = False
        self._reconnect_task: asyncio.Task[None] | None = None
        self._background_tasks: set[asyncio.Task[None]] = set()
        self._connect_started = 0.0
        self._buffered_session_id: str | None = None
        self._finalize_event: asyncio.Event | None = None
        # Per vendor session; see _reset_stream_state().
        self._stream_bytes = 0
        self._stream_timeline = AudioTimeline()
        self._stream_origin_ms = 0
        self._owners: list[tuple[int, dict[str, Any]]] = []
        self._utterances: dict[str, Utterance] = {}
        self._covered_ms = 0
        self._last_voiced_end_ms = -1
        self._last_voiced_send = 0.0
        self._last_user_send = 0.0
        self._resolved_language = ""

    # ------------------------------------------------------------------
    # Identity and configuration
    # ------------------------------------------------------------------
    @override
    def vendor(self) -> str:
        return "shisa"

    @override
    def vendor_metadata(self) -> dict[str, Any]:
        if self.config is None:
            return {}
        return {
            "api_key": self.config.api_key,
            "url": redact_url(self.config.url),
            "language": self.config.language,
        }

    @override
    async def on_init(self, ten_env: AsyncTenEnv) -> None:
        await super().on_init(ten_env)
        config_json, error = await ten_env.get_property_to_json("")
        try:
            if error:
                raise ValueError(str(error))
            config = ShisaASRConfig.model_validate_json(config_json)
            config.update(config.params)
            config.validate_config()
            self.config = config
            ten_env.log_info(
                f"config: {config.to_str(sensitive_handling=True)}",
                category=LOG_CATEGORY_KEY_POINT,
            )
            if config.dump:
                self.audio_dumper = Dumper(
                    os.path.join(config.dump_path, "shisa_asr_in.pcm")
                )
                await self.audio_dumper.start()
        except Exception as error:  # pylint: disable=broad-exception-caught
            ten_env.log_error(f"invalid property: {error}")
            self.config = None
            self.auto_connect = False
            self._session_fatal = True
            await self.send_asr_error(
                ModuleError(
                    module=MODULE_NAME_ASR,
                    code=ModuleErrorCode.FATAL_ERROR.value,
                    message=f"invalid config: {error}",
                )
            )

    @override
    async def on_stop(self, ten_env: AsyncTenEnv) -> None:
        try:
            await super().on_stop(ten_env)
        finally:
            await self._stop_audio_dumper()

    @override
    async def on_deinit(self, ten_env: AsyncTenEnv) -> None:
        try:
            self.stopped = True
            await self.stop_connection()
            await super().on_deinit(ten_env)
        finally:
            await self._stop_audio_dumper()

    async def _stop_audio_dumper(self) -> None:
        async with self._dump_lock:
            if self.audio_dumper is not None:
                await self.audio_dumper.stop()
                self.audio_dumper = None

    @override
    def input_audio_sample_rate(self) -> int:
        return 16000

    @override
    def input_audio_channels(self) -> int:
        return 1

    @override
    def input_audio_sample_width(self) -> int:
        return SAMPLE_WIDTH

    @override
    def buffer_strategy(self) -> ASRBufferConfig:
        # About 5 minutes of 16 kHz PCM16; the oldest frames go first.
        return ASRBufferConfigModeKeep(byte_limit=10 * 1024 * 1024)

    # ------------------------------------------------------------------
    # Connection lifecycle
    # ------------------------------------------------------------------
    @override
    def is_connected(self) -> bool:
        return bool(
            not self._opening
            and not self._connection_stopping
            and not self._session_fatal
            and not self.stopped
            and self.client is not None
            and self.client.connected
        )

    @override
    async def start_connection(self) -> None:
        async with self._lifecycle_lock:
            if self.is_connected():
                return
            if self.stopped or self._session_fatal or self.config is None:
                await self.on_disconnected(message="connection disabled")
                return
            await self._close_client(graceful=False)
            self._opening = True
            self._error_reported = False
            self._connect_started = time.monotonic()
            generation = self._generation
            client = ShisaASRClient(
                url=self.config.url,
                api_key=self.config.api_key,
                session_update=self.config.session_update(),
                on_message=partial(self._handle_message, generation=generation),
                on_close=partial(self._handle_close, generation=generation),
            )
            self.client = client
            try:
                created = await client.connect()
            except asyncio.CancelledError:
                await self._close_client(graceful=False)
                raise
            except Exception as error:  # pylint: disable=broad-exception-caught
                self._opening = False
                await self._handle_connect_failure(error)
                return
            if generation != self._generation or self.stopped:
                self._opening = False
                return
            await self._on_session_created(created, generation)

    async def _on_session_created(
        self, event: dict[str, Any], generation: int
    ) -> None:
        delay = int((time.monotonic() - self._connect_started) * 1000)
        self.ten_env.log_info(
            "vendor_status_changed: session created "
            f"{event.get('session_id', '')}",
            category=LOG_CATEGORY_VENDOR,
        )
        async with self._audio_lock:
            if generation != self._generation:
                return
            self._reset_stream_state()
            self._stream_origin_ms = (
                self.audio_timeline.get_total_user_audio_duration()
            )
        await self.send_connect_delay_metrics(delay)
        await self.on_connected()
        async with self._audio_lock:
            self._opening = False
            if generation == self._generation:
                await self._flush_buffered_frames_locked()

    async def _handle_connect_failure(self, error: Exception) -> None:
        status: int | None = None
        vendor_code = "connection_error"
        message = f"{type(error).__name__}: {error}"
        fatal = False
        if isinstance(error, InvalidStatus):
            status = error.response.status_code
            vendor_code = str(status)
            body = bytes(error.response.body or b"")
            try:
                detail = json.loads(body).get("error", {})
                if isinstance(detail, dict) and detail.get("code"):
                    vendor_code = str(detail["code"])
                    message = f"HTTP {status} {vendor_code}: " + str(
                        detail.get("message") or ""
                    )
            except (ValueError, AttributeError):
                message = f"HTTP {status}"
            # 401/403 and other client errors are configuration problems;
            # 408/429 and 5xx are capacity or transport and are retried,
            # except a funding or plan code, which never clears by retrying.
            fatal = (
                400 <= status < 500 and status not in {408, 429}
            ) or vendor_code in ACCESS_ERROR_CODES
        elif isinstance(error, SessionRejected):
            vendor_code = error.code
            message = f"session rejected: {error.code}: {error}"
            fatal = error.code in ACCESS_ERROR_CODES or (
                bool(error.event.get("fatal", True))
                and (
                    error.code in CONFIG_ERROR_CODES
                    or error.code.endswith("access_denied")
                )
            )
        elif isinstance(error, asyncio.TimeoutError):
            vendor_code = "handshake_timeout"
            message = "Shisa ASR handshake timed out"
        self._session_fatal = self._session_fatal or fatal
        severity = (
            ModuleErrorCode.FATAL_ERROR.value
            if fatal
            else ModuleErrorCode.NON_FATAL_ERROR.value
        )
        vendor_info = ModuleErrorVendorInfo(
            vendor=self.vendor(), code=vendor_code, message=message
        )
        self.ten_env.log_error(
            f"vendor_error: connect failed: {message}",
            category=LOG_CATEGORY_VENDOR,
        )
        if self.stopped or self._connection_stopping:
            await self.on_disconnected(message="stopped")
            await self._close_client(graceful=False)
            return
        await self.send_asr_error(
            ModuleError(
                module=MODULE_NAME_ASR,
                code=severity,
                message=f"Shisa ASR connection failed: {message}",
            ),
            vendor_info,
        )
        await self.on_disconnected(
            code=severity, message=message, vendor_info=vendor_info
        )
        await self._close_client(graceful=False)
        self._schedule_reconnect()

    @override
    async def stop_connection(self) -> None:
        self._connection_stopping = True
        try:
            task = self._reconnect_task
            if task and task is not asyncio.current_task():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
            self._reconnect_task = None
            # A stalled handshake holds the lifecycle lock; abort it first.
            client = self.client
            if self._opening and client is not None:
                await client.close(graceful=False)
            async with self._lifecycle_lock:
                await self._close_client(graceful=True)
        finally:
            self._connection_stopping = False

    async def _close_client(self, graceful: bool) -> None:
        async with self._audio_lock:
            client = self.client
            self.client = None
            self._generation += 1
            self._release_finalize()
        if client is not None:
            await client.close(graceful=graceful)

    async def _handle_close(
        self,
        code: int,
        reason: str,
        close_exception: BaseException | None,
        *,
        generation: int,
    ) -> None:
        if (
            self.stopped
            or self._connection_stopping
            or generation != self._generation
        ):
            return
        async with self._audio_lock:
            if generation != self._generation:
                return
            self._release_finalize()
        normal = isinstance(close_exception, ConnectionClosedOK)
        self.ten_env.log_warn(
            f"vendor_status_changed: closed {code} {reason}",
            category=LOG_CATEGORY_VENDOR,
        )
        severity = (
            ModuleErrorCode.FATAL_ERROR.value
            if self._session_fatal
            else ModuleErrorCode.NON_FATAL_ERROR.value
        )
        vendor_info = ModuleErrorVendorInfo(
            vendor=self.vendor(), code=str(code), message=reason
        )
        if not normal and not self._error_reported:
            self._error_reported = True
            await self.send_asr_error(
                ModuleError(
                    module=MODULE_NAME_ASR,
                    code=severity,
                    message=f"Shisa ASR connection closed: {code} {reason}",
                ),
                vendor_info,
            )
        await self.on_disconnected(
            code=0 if normal else severity,
            message=reason,
            vendor_info=None if normal else vendor_info,
        )
        self._schedule_reconnect()

    def _schedule_reconnect(self) -> None:
        if (
            self.stopped
            or self._connection_stopping
            or self._session_fatal
            or self.config is None
        ):
            return
        if self._reconnect_task is None or self._reconnect_task.done():
            self._reconnect_task = asyncio.create_task(self._reconnect_loop())

    async def _reconnect_loop(self) -> None:
        delay = self.reconnect_base_delay
        try:
            while not self.stopped and not self._session_fatal:
                await asyncio.sleep(delay)
                if self.stopped or self.is_connected():
                    return
                await self._ensure_connection()
                if self.is_connected():
                    return
                delay = min(delay * 2, self.reconnect_max_delay)
        finally:
            if self._reconnect_task is asyncio.current_task():
                self._reconnect_task = None

    # ------------------------------------------------------------------
    # Audio
    # ------------------------------------------------------------------
    def _reset_stream_state(self) -> None:
        """Forget per-vendor-session state; called at session.created."""
        self._stream_bytes = 0
        self._stream_timeline = AudioTimeline()
        self._stream_origin_ms = 0
        self._owners = []
        self._utterances = {}
        self._covered_ms = 0
        self._last_voiced_end_ms = -1
        self._last_voiced_send = 0.0
        self._last_user_send = 0.0
        self._resolved_language = ""

    def _stream_ms(self) -> int:
        return self._stream_bytes * 1000 // (16000 * SAMPLE_WIDTH)

    @override
    async def send_audio(
        self, frame: AudioFrame, session_id: Optional[str]
    ) -> bool:
        async with self._audio_lock:
            if not self.is_connected():
                return False
            return await self._send_frame_locked(frame, session_id)

    async def _handle_audio_frame(
        self, ten_env: AsyncTenEnv, audio_frame: AudioFrame
    ) -> None:
        if not audio_frame.get_buf():
            return
        # Serialize live frames with the post-handshake drain so buffered
        # audio is always sent first and only once.
        async with self._audio_lock:
            if self.is_connected():
                if await self._flush_buffered_frames_locked():
                    if await self._send_frame_locked(audio_frame, None):
                        return
            await self._buffer_frame_locked(ten_env, audio_frame)

    def _frame_metadata(self, frame: AudioFrame) -> dict[str, Any]:
        getter = getattr(frame, "get_property_to_json", None)
        if getter is None:
            return {}
        try:
            raw, error = getter("metadata")
        except Exception:  # pylint: disable=broad-exception-caught
            return {}
        if error or not raw:
            return {}
        try:
            value = json.loads(raw)
        except (TypeError, ValueError):
            return {}
        return copy.deepcopy(value) if isinstance(value, dict) else {}

    def _session_of(self, metadata: dict[str, Any]) -> str | None:
        value = metadata.get("session_id", self.session_id)
        return value if isinstance(value, str) else None

    async def _buffer_frame_locked(
        self, ten_env: AsyncTenEnv, frame: AudioFrame
    ) -> None:
        metadata = self._frame_metadata(frame)
        session_id = self._session_of(metadata)
        if (
            not self.buffered_frames.empty()
            and session_id != self._buffered_session_id
        ):
            # Audio for an older TEN session would be transcribed as the new
            # one after reconnect. The newer session supersedes it.
            self._discard_buffered_frames_locked()
        self._buffered_session_id = session_id
        if metadata:
            self.metadata = copy.deepcopy(metadata)
            if session_id is not None:
                self.session_id = session_id
        await super()._handle_audio_frame(ten_env, frame)

    def _discard_buffered_frames_locked(self) -> None:
        while not self.buffered_frames.empty():
            frame = self.buffered_frames.get_nowait()
            self.audio_timeline.add_dropped_audio(
                self._duration_ms(len(frame.get_buf()))
            )
            self.dropped_audio_frames += 1
        self.buffered_frames_size = 0
        self._buffered_session_id = None

    @staticmethod
    def _duration_ms(byte_count: int) -> int:
        return byte_count * 1000 // (16000 * SAMPLE_WIDTH)

    async def _flush_buffered_frames_locked(self) -> bool:
        frames = []
        while not self.buffered_frames.empty():
            frames.append(self.buffered_frames.get_nowait())
        self.buffered_frames_size = 0
        for index, frame in enumerate(frames):
            if not await self._send_frame_locked(frame, None):
                # Keep the failed frame first, then the rest in order.
                for pending in frames[index:]:
                    self.buffered_frames.put_nowait(pending)
                    self.buffered_frames_size += len(pending.get_buf())
                return False
        self._buffered_session_id = None
        return True

    def _is_voiced(self, pcm: bytes) -> bool:
        if self.config is None or len(pcm) < SAMPLE_WIDTH:
            return False
        samples = array.array("h")
        samples.frombytes(pcm[: len(pcm) - len(pcm) % SAMPLE_WIDTH])
        if sys.byteorder == "big":
            samples.byteswap()
        energy = sum(value * value for value in samples) / len(samples)
        return math.sqrt(energy) >= self.config.voiced_rms_threshold

    async def _send_frame_locked(
        self, frame: AudioFrame, session_id: Optional[str]
    ) -> bool:
        client = self.client
        if client is None or not client.connected:
            return False
        pcm = bytes(frame.get_buf())
        if not pcm:
            return False
        metadata = self._frame_metadata(frame)
        owner_session = self._session_of(metadata) if metadata else session_id
        if not metadata:
            metadata = copy.deepcopy(self.metadata or {})
            if owner_session is not None:
                metadata.setdefault("session_id", owner_session)
        try:
            await client.send_audio(pcm)
        except Exception as error:  # pylint: disable=broad-exception-caught
            client.connected = False
            self.ten_env.log_warn(
                f"vendor_error: audio send failed: {error}",
                category=LOG_CATEGORY_VENDOR,
            )
            # Hold a reference: the loop keeps only weak refs to tasks.
            task = asyncio.create_task(
                self._handle_close(
                    -1, str(error), error, generation=self._generation
                )
            )
            self._background_tasks.add(task)
            task.add_done_callback(self._background_tasks.discard)
            return False
        start_ms = self._stream_ms()
        self._record_owner(start_ms, metadata)
        self.metadata = copy.deepcopy(metadata)
        if owner_session is not None:
            self.session_id = owner_session
        self._stream_bytes += len(pcm)
        duration = self._stream_ms() - start_ms
        self._stream_timeline.add_user_audio(duration)
        self.audio_timeline.add_user_audio(duration)
        self._last_user_send = time.monotonic()
        if self._is_voiced(pcm):
            self._last_voiced_end_ms = self._stream_ms()
            self._last_voiced_send = self._last_user_send
        self.sent_buffer_length += len(pcm)
        if self.first_audio_time is None:
            self.first_audio_time = asyncio.get_running_loop().time()
        async with self._dump_lock:
            if self.audio_dumper is not None:
                await self.audio_dumper.push_bytes(pcm)
        self._check_finalize_locked()
        return True

    def _record_owner(self, start_ms: int, metadata: dict[str, Any]) -> None:
        if self._owners and self._session_of(
            self._owners[-1][1]
        ) == self._session_of(metadata):
            merged = copy.deepcopy(self._owners[-1][1])
            merged.update(metadata)
            self._owners[-1] = (self._owners[-1][0], merged)
            return
        self._owners.append((start_ms, copy.deepcopy(metadata)))

    def _owner_at(self, stream_ms: int) -> dict[str, Any]:
        owner: dict[str, Any] = {}
        for start, metadata in self._owners:
            if start > stream_ms:
                break
            owner = metadata
        if not owner and self._owners:
            owner = self._owners[0][1]
        return copy.deepcopy(owner or self.metadata or {})

    async def _send_silence_locked(self, duration_ms: int) -> bool:
        client = self.client
        if client is None or not client.connected:
            return False
        size = 16000 * SAMPLE_WIDTH * duration_ms // 1000
        try:
            await client.send_audio(b"\x00" * size)
        except Exception:  # pylint: disable=broad-exception-caught
            return False
        before = self._stream_ms()
        self._stream_bytes += size
        added = self._stream_ms() - before
        self._stream_timeline.add_silence_audio(added)
        self.audio_timeline.add_silence_audio(added)
        self._check_finalize_locked()
        return True

    # ------------------------------------------------------------------
    # Finalize
    # ------------------------------------------------------------------
    @override
    async def on_data(self, ten_env: AsyncTenEnv, data: Data) -> None:
        if data.get_name() != "asr_finalize":
            await super().on_data(ten_env, data)
            return
        metadata = copy.deepcopy(self.metadata or {})
        raw, error = data.get_property_to_json("")
        if not error and raw:
            try:
                payload = json.loads(raw)
                if isinstance(payload, dict) and isinstance(
                    payload.get("metadata"), dict
                ):
                    metadata = copy.deepcopy(payload["metadata"])
            except (TypeError, ValueError) as exc:
                ten_env.log_warn(f"invalid finalize metadata: {exc}")
        async with self._finalize_lock:
            token = self._finalize_context.set(metadata)
            try:
                await super().on_data(ten_env, data)
            finally:
                self._finalize_context.reset(token)

    @override
    async def finalize(self, _session_id: Optional[str]) -> None:
        metadata = self._finalize_context.get()
        if metadata is None:
            async with self._finalize_lock:
                await self._finalize_impl(copy.deepcopy(self.metadata or {}))
            return
        await self._finalize_impl(metadata)

    def _pending_locked(self) -> bool:
        """True while the server may still owe a final for sent speech."""
        if any(not u.done for u in self._utterances.values()):
            return True
        if self._last_voiced_end_ms <= self._covered_ms:
            return False
        # Voiced audio the server has not reported as an utterance. Once the
        # server has had the grace window of later audio, in stream time and
        # in wall time, without opening one, the energy was not speech.
        assert self.config is not None
        grace = self.config.finalize_grace_ms
        quiet_stream = self._stream_ms() - self._last_voiced_end_ms
        quiet_wall = (time.monotonic() - self._last_voiced_send) * 1000
        return quiet_stream < grace or quiet_wall < grace

    def _check_finalize_locked(self) -> None:
        event = self._finalize_event
        if event is not None and not event.is_set():
            if not self._pending_locked():
                event.set()

    def _release_finalize(self) -> None:
        if self._finalize_event is not None:
            self._finalize_event.set()

    async def _finalize_impl(self, metadata: dict[str, Any]) -> None:
        finalize_id = self.finalize_id
        event = asyncio.Event()
        feeder: asyncio.Task[None] | None = None
        try:
            async with self._audio_lock:
                if not self.is_connected() or self.config is None:
                    # This turn is closed; never replay its buffered audio
                    # into a later connection.
                    self._discard_buffered_frames_locked()
                    return
                if not await self._flush_buffered_frames_locked():
                    self._discard_buffered_frames_locked()
                    return
                if not self._pending_locked():
                    return
                self._finalize_event = event
                timeout = self.config.finalize_timeout_ms / 1000
            feeder = asyncio.create_task(self._feed_silence(event))
            try:
                await asyncio.wait_for(event.wait(), timeout=timeout)
            except asyncio.TimeoutError:
                self.ten_env.log_warn(
                    "Shisa finalize timed out waiting for a final result",
                    category=LOG_CATEGORY_KEY_POINT,
                )
        finally:
            if feeder is not None:
                feeder.cancel()
                await asyncio.gather(feeder, return_exceptions=True)
            if self._finalize_event is event:
                self._finalize_event = None
            self.last_finalize_time = None
            # Echo the request's own id and metadata; the base helper would
            # use metadata from whichever frame arrived last.
            end = Data.create("asr_finalize_end")
            end.set_property_from_json(
                None,
                json.dumps({"finalize_id": finalize_id, "metadata": metadata}),
            )
            await self.ten_env.send_data(end)
            self.ten_env.log_info(
                f"send asr_finalize_end, finalize_id: {finalize_id}",
                category=LOG_CATEGORY_KEY_POINT,
            )

    async def _feed_silence(self, event: asyncio.Event) -> None:
        """Advance an idle stream in real time so the server VAD endpoints."""
        step = SILENCE_STEP_MS / 1000
        while not event.is_set():
            await asyncio.sleep(step)
            async with self._audio_lock:
                if event.is_set() or not self.is_connected():
                    return
                if time.monotonic() - self._last_user_send >= step:
                    await self._send_silence_locked(SILENCE_STEP_MS)

    # ------------------------------------------------------------------
    # Vendor events
    # ------------------------------------------------------------------
    async def _handle_message(
        self, event: dict[str, Any], *, generation: int
    ) -> None:
        if self.stopped or generation != self._generation:
            return
        kind = event.get("type")
        if kind == "speech_started":
            async with self._audio_lock:
                if generation == self._generation:
                    self._open_utterance(event)
        elif kind == "speech_stopped":
            async with self._audio_lock:
                if generation == self._generation:
                    self._stop_utterance(event)
                    self._check_finalize_locked()
        elif kind == "asr.partial_result":
            await self._publish(event, final=False, generation=generation)
        elif kind == "asr.final_result":
            await self._publish(event, final=True, generation=generation)
        elif kind in (
            "session.language_detected",
            "utterance.language_detected",
        ):
            language = str(event.get("language") or "")
            if kind == "session.language_detected" and language:
                self._resolved_language = language
        elif kind == "error":
            await self._handle_vendor_error(event, generation)
        elif kind == "session.usage":
            self.ten_env.log_debug(
                f"vendor_result: usage {json.dumps(event.get('usage', {}))}",
                category=LOG_CATEGORY_VENDOR,
            )

    def _open_utterance(self, event: dict[str, Any]) -> Utterance:
        utterance_id = str(event.get("utterance_id") or "")
        utterance = self._utterances.get(utterance_id)
        if utterance is None:
            utterance = Utterance(start_ms=int(event.get("audio_start_ms", 0)))
            self._utterances[utterance_id] = utterance
        return utterance

    def _stop_utterance(self, event: dict[str, Any]) -> None:
        utterance = self._open_utterance(event)
        end = int(event.get("audio_end_ms", self._stream_ms()))
        utterance.stopped_end_ms = end
        if (
            utterance.whole_final
            or utterance.final_end_ms >= end - END_TOLERANCE_MS
        ):
            self._complete_utterance(utterance)
        else:
            utterance.done = False

    def _complete_utterance(self, utterance: Utterance) -> None:
        utterance.done = True
        end = max(utterance.final_end_ms, utterance.stopped_end_ms or 0)
        self._covered_ms = max(self._covered_ms, end)

    async def _publish(
        self, event: dict[str, Any], *, final: bool, generation: int
    ) -> None:
        async with self._audio_lock:
            if generation != self._generation:
                return
            utterance = self._open_utterance(event)
            start = int(event.get("audio_start_ms", utterance.start_ms))
            end = int(event.get("audio_end_ms", start))
            if final:
                # A continuation final for a long utterance may precede the
                # rest of it; any other final is authoritative.
                utterance.final_end_ms = max(utterance.final_end_ms, end)
                utterance.whole_final = not event.get("continuation_of")
                stopped = utterance.stopped_end_ms
                if utterance.whole_final or (
                    stopped is not None
                    and utterance.final_end_ms >= stopped - END_TOLERANCE_MS
                ):
                    self._complete_utterance(utterance)
            elif end > utterance.final_end_ms:
                # New speech in an utterance that had a final reopens it.
                utterance.done = False
                utterance.whole_final = False
            text = str(event.get("text") or "").strip()
            if text:
                await self._send_result_locked(event, text, final, start, end)
            if final:
                self._check_finalize_locked()

    async def _send_result_locked(
        self,
        event: dict[str, Any],
        text: str,
        final: bool,
        start: int,
        end: int,
    ) -> None:
        start_ms = self._stream_origin_ms + (
            self._stream_timeline.get_audio_duration_before_time(max(0, start))
        )
        end_ms = self._stream_origin_ms + (
            self._stream_timeline.get_audio_duration_before_time(
                max(start, end)
            )
        )
        metadata = self._owner_at(start)
        asr_info = metadata.get("asr_info")
        asr_info = copy.deepcopy(asr_info) if isinstance(asr_info, dict) else {}
        asr_info.update(
            {
                "vendor": self.vendor(),
                "utterance_id": event.get("utterance_id", ""),
                "result_id": event.get("result_id", ""),
                "vendor_session_id": event.get("session_id", ""),
            }
        )
        if event.get("continuation_of"):
            asr_info["continuation_of"] = event["continuation_of"]
        metadata["asr_info"] = asr_info
        language = str(
            event.get("language")
            or self._resolved_language
            or (self.config.language if self.config else "")
        )
        # The base class shallow-merges self.metadata into the result;
        # make the owner of this audio span current for the send.
        previous = self.metadata
        self.metadata = metadata
        try:
            await self.send_asr_result(
                ASRResult(
                    text=text,
                    final=final,
                    start_ms=start_ms,
                    duration_ms=max(0, end_ms - start_ms),
                    language=LANGUAGE_LOCALES.get(language, language),
                    words=[],
                    metadata=copy.deepcopy(metadata),
                )
            )
        finally:
            self.metadata = previous

    async def _handle_vendor_error(
        self, event: dict[str, Any], generation: int
    ) -> None:
        code = vendor_error_code(event) or "unknown"
        message = str(event.get("message") or "Shisa ASR error")
        access_error = code in ACCESS_ERROR_CODES
        session_fatal = bool(event.get("fatal")) or access_error
        config_error = code in CONFIG_ERROR_CODES or access_error
        async with self._audio_lock:
            if generation != self._generation:
                return
            utterance_id = event.get("utterance_id")
            if utterance_id and code in UTTERANCE_FAILURE_CODES:
                utterance = self._utterances.get(str(utterance_id))
                if utterance is not None and not utterance.done:
                    self._complete_utterance(utterance)
                self._check_finalize_locked()
            if session_fatal and config_error:
                self._session_fatal = True
        fatal = session_fatal and config_error
        if session_fatal:
            # The close that follows must not report the same failure again.
            self._error_reported = True
        self.ten_env.log_error(
            f"vendor_error: {code}: {message} fatal={session_fatal}",
            category=LOG_CATEGORY_VENDOR,
        )
        await self.send_asr_error(
            ModuleError(
                module=MODULE_NAME_ASR,
                code=(
                    ModuleErrorCode.FATAL_ERROR.value
                    if fatal
                    else ModuleErrorCode.NON_FATAL_ERROR.value
                ),
                message=message,
            ),
            ModuleErrorVendorInfo(
                vendor=self.vendor(), code=code, message=message
            ),
        )
