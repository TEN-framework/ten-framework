#
# This file is part of TEN Framework, an open source project.
# Licensed under the Apache License, Version 2.0.
# See the LICENSE file for more information.
#
import asyncio
import copy
import json
import time
from pathlib import Path
from typing import Any

from ten_ai_base.asr import (
    ASRBufferConfig,
    ASRBufferConfigModeKeep,
    ASRResult,
    AsyncASRBaseExtension,
)
from ten_ai_base.const import LOG_CATEGORY_KEY_POINT, LOG_CATEGORY_VENDOR
from ten_ai_base.dumper import Dumper
from ten_ai_base.message import (
    ModuleConnectionStatus,
    ModuleError,
    ModuleErrorCode,
    ModuleErrorVendorInfo,
)
from ten_ai_base.struct import ASRWord
from ten_runtime import AsyncTenEnv, AudioFrame, Data
from typing_extensions import override

from .client import (
    YatingASRClient,
    YatingClientError,
    YatingConnectionClosed,
    client_error,
)
from .config import YatingASRConfig, safe_error, safe_url
from .const import CHANNELS, SAMPLE_RATE, SAMPLE_WIDTH, VENDOR


class YatingASRExtension(AsyncASRBaseExtension):
    """TEN adapter for Yating's one-token-per-WebSocket ASR protocol."""

    def __init__(self, name: str) -> None:
        super().__init__(name)
        self.config: YatingASRConfig | None = None
        self.client: YatingASRClient | None = None
        self.audio_dumper: Dumper | None = None

        self._init_failed = False
        self._permanent_error: YatingClientError | None = None
        self._connection_swapping = False
        self._connection_epoch = 0
        self._connect_started_at = 0.0
        self._listener_task: asyncio.Task[None] | None = None
        self._reconnect_task: asyncio.Task[None] | None = None
        self._reconnect_attempt = 0
        self._pending_vendor_metrics: tuple[int, dict[str, Any]] | None = None

        # Lock order is swap -> I/O. Result callbacks acquire neither.
        self._swap_lock = asyncio.Lock()
        self._io_lock = asyncio.Lock()
        self._input_lock = asyncio.Lock()
        self._ingress_lock = asyncio.Lock()
        self._metadata_lock = asyncio.Lock()
        self._finalize_lock = asyncio.Lock()

        self._audio_queue_drained = asyncio.Event()
        self._audio_queue_drained.set()
        self._pending_audio = bytearray()
        self._pending_session_id: str | None = None
        self._buffered_session: str | None = None
        self._sent_audio_bytes = 0
        self._dropped_audio_bytes = 0
        self._connection_origin_ms = 0
        self._final_cursor_ms = 0

        self._turn_saw_result = False
        self._turn_saw_final = False
        self._last_partial_text = ""
        self._last_final_key: tuple[Any, ...] | None = None
        self._utterance_metadata: dict[str, Any] | None = None

        self._finalize_active = False
        self._finalize_context: dict[str, Any] | None = None
        self._finalize_saw_eof = False
        self._finalize_transport_error_reported = False
        self._finalize_progress = asyncio.Event()

    @override
    def vendor(self) -> str:
        return VENDOR

    @override
    def vendor_metadata(self) -> dict[str, Any]:
        if self.config is None:
            return {}
        return {
            "url": safe_url(self.config.url),
            "token_url": safe_url(self.config.token_url),
            "pipeline": self.config.pipeline,
            "language": self.config.language,
            "custom_model": bool(self.config.s3_cus_model_key),
        }

    @override
    async def on_init(self, ten_env: AsyncTenEnv) -> None:
        await super().on_init(ten_env)
        try:
            config_json, error = await ten_env.get_property_to_json("")
            if error:
                raise ValueError("failed to read configuration")
            self.config = YatingASRConfig.model_validate_json(config_json)
            self.config.update_params()
            ten_env.log_info(
                f"config: {self.config.to_str(sensitive_handling=True)}",
                category=LOG_CATEGORY_KEY_POINT,
            )
            await self._start_dumper()
        except Exception as error:
            self._init_failed = True
            self.config = None
            message = safe_error(error)
            ten_env.log_error(
                f"invalid property: {message}",
                category=LOG_CATEGORY_KEY_POINT,
            )
            await self.send_asr_error(
                ModuleError(
                    module="asr",
                    code=ModuleErrorCode.FATAL_ERROR.value,
                    message=message,
                    vendor_info=ModuleErrorVendorInfo(
                        vendor=self.vendor(),
                        code="invalid_config",
                        message=message,
                    ),
                )
            )

    @override
    async def _ensure_connection(self) -> None:
        if self._connection_disabled():
            return
        self._connection_requested = True
        async with self._connection_lock:
            if self._connection_disabled() or self._safe_is_connected():
                return
            await self.start_connection()

    def _connection_disabled(self) -> bool:
        return bool(self.stopped or self._init_failed or self._permanent_error)

    @override
    async def start_connection(self) -> None:
        if self._connection_disabled():
            return
        config = self.config
        if config is None:
            self._init_failed = True
            await self.on_disconnected(
                code=ModuleErrorCode.FATAL_ERROR.value,
                message="Yating ASR is not configured",
            )
            return

        setup_error: YatingClientError | None = None
        client: YatingASRClient | None = None
        async with self._swap_lock:
            if self._connection_disabled() or self.is_connected():
                return
            self._connection_swapping = True
            if self.client is not None:
                await self._drop_active_locked()

            self._connection_epoch += 1
            epoch = self._connection_epoch
            self._connection_origin_ms = self._provider_audio_duration_ms()
            self._connect_started_at = time.monotonic()
            client = YatingASRClient(config)
            self.client = client
            try:
                await client.connect()
            except asyncio.CancelledError:
                if self.client is client:
                    self.client = None
                    self._connection_epoch += 1
                await client.close()
                self._connection_swapping = False
                raise
            except Exception as error:
                setup_error = client_error(error)
                if self.client is client:
                    self.client = None
                    self._connection_epoch += 1
                await client.close()
                self._connection_swapping = False
            else:
                try:
                    # Resolve the session that will be replayed before sending
                    # any partial chunk retained from the old connection.
                    self._requeue_buffered_frames()
                    async with self._io_lock:
                        self._discard_pending_for_session(self.session_id)
                        await self._flush_pending_locked(
                            include_remainder=False
                        )
                except Exception as error:
                    setup_error = client_error(error)
                    await self._drop_active_locked()
                    self._connection_swapping = False
                else:
                    self._reconnect_attempt = 0
                    await self.on_connected()
                    self._connection_swapping = False
                    self._listener_task = asyncio.create_task(
                        self._listen(client, epoch)
                    )
                    self._pending_vendor_metrics = (
                        epoch,
                        {
                            "token_latency_ms": client.token_latency_ms,
                            "ready_latency_ms": client.ready_latency_ms,
                        },
                    )
                    await self.send_connect_delay_metrics(
                        int(
                            (time.monotonic() - self._connect_started_at) * 1000
                        )
                    )

        if setup_error is not None:
            await self._report_connection_failure(setup_error)

    @override
    def is_connected(self) -> bool:
        return (
            not self.stopped
            and not self._connection_swapping
            and self.client is not None
            and self.client.is_ready
            and self._permanent_error is None
        )

    @override
    async def stop_connection(self) -> None:
        task, self._reconnect_task = self._reconnect_task, None
        if task is not None and task is not asyncio.current_task():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        async with self._swap_lock:
            await self._drop_active_locked()

    @override
    async def on_stop(self, ten_env: AsyncTenEnv) -> None:
        self.stopped = True
        self._audio_queue_drained.set()
        self._finalize_progress.set()
        try:
            await super().on_stop(ten_env)
        finally:
            await self._stop_dumper()

    @override
    async def on_deinit(self, ten_env: AsyncTenEnv) -> None:
        self.stopped = True
        self._audio_queue_drained.set()
        self._finalize_progress.set()
        try:
            await self.stop_connection()
        finally:
            await self._stop_dumper()
            await super().on_deinit(ten_env)

    @override
    def input_audio_sample_rate(self) -> int:
        return SAMPLE_RATE

    @override
    def input_audio_channels(self) -> int:
        return CHANNELS

    @override
    def input_audio_sample_width(self) -> int:
        return SAMPLE_WIDTH

    @override
    def buffer_strategy(self) -> ASRBufferConfig:
        byte_limit = (
            self.config.audio_buffer_byte_limit
            if self.config is not None
            else 10 * 1024 * 1024
        )
        return ASRBufferConfigModeKeep(byte_limit=byte_limit)

    @override
    async def on_audio_frame(
        self, ten_env: AsyncTenEnv, audio_frame: AudioFrame
    ) -> None:
        async with self._ingress_lock:
            if self.stopped:
                return
            if self.audio_dumper is not None:
                await self.audio_dumper.push_bytes(bytes(audio_frame.get_buf()))
            if (
                not self.is_connected()
                and self.connection_status != ModuleConnectionStatus.CONNECTING
                and self._connection_requested
            ):
                self._schedule_reconnect()
            self._audio_queue_drained.clear()
            await super().on_audio_frame(ten_env, audio_frame)

    async def _handle_audio_frame(
        self, ten_env: AsyncTenEnv, audio_frame: AudioFrame
    ) -> None:
        try:
            async with self._input_lock:
                await self._consume_audio_frame(ten_env, audio_frame)
        finally:
            if self.audio_frames_queue.empty():
                self._audio_queue_drained.set()

    async def _consume_audio_frame(
        self, ten_env: AsyncTenEnv, audio_frame: AudioFrame
    ) -> None:
        frame_size = len(audio_frame.get_buf())
        if frame_size == 0:
            ten_env.log_warn("send_frame: empty pcm_frame detected.")
            return
        if not self.is_connected():
            policy = self.buffer_strategy()
            frame_session = self._frame_session_id(audio_frame)
            if frame_session is None:
                frame_session = self._buffered_session or self.session_id
            async with self._io_lock:
                self._discard_pending_for_session(frame_session)
            if (
                not self.buffered_frames.empty()
                and frame_session != self._buffered_session
            ):
                self._discard_buffered_frames()
            self._buffered_session = frame_session
            if frame_size > policy.byte_limit:
                self._record_dropped_audio(frame_size)
                return
            while self.buffered_frames_size + frame_size > policy.byte_limit:
                if self.buffered_frames.empty():
                    break
                dropped = self.buffered_frames.get_nowait()
                dropped_size = len(dropped.get_buf())
                self.buffered_frames_size -= dropped_size
                self._record_dropped_audio(dropped_size)
            self.buffered_frames.put_nowait(audio_frame)
            self.buffered_frames_size += frame_size
            return
        epoch = self._connection_epoch
        await super()._handle_audio_frame(ten_env, audio_frame)
        frame_session = self._frame_session_id(audio_frame) or self.session_id
        await self._send_pending_vendor_metrics(epoch, frame_session)

    @override
    async def send_audio(
        self, frame: AudioFrame, session_id: str | None
    ) -> bool:
        if session_id is not None:
            session_id = str(session_id)
        epoch = self._connection_epoch
        error: YatingClientError | None = None
        frame_buffer = frame.lock_buf()
        try:
            audio = bytes(frame_buffer)
            async with self._io_lock:
                if not self.is_connected() or epoch != self._connection_epoch:
                    return False
                self._discard_pending_for_session(session_id)
                if not self._pending_audio:
                    self._pending_session_id = session_id
                self._pending_audio.extend(audio)
                sent_bytes = await self._flush_pending_locked(
                    include_remainder=False
                )
                return sent_bytes > 0 and epoch == self._connection_epoch
        except Exception as caught:
            error = client_error(caught)
        finally:
            frame.unlock_buf(frame_buffer)
        if error is not None:
            await self._lose_connection(error, epoch)
        return False

    async def _flush_pending_locked(self, *, include_remainder: bool) -> int:
        config = self.config
        client = self.client
        if config is None or client is None or not client.is_ready:
            raise YatingClientError(
                "not_ready",
                "Yating ASR connection is not ready",
                retryable=True,
            )
        chunk_size = config.chunk_size_bytes
        sent_bytes = 0
        while len(self._pending_audio) >= chunk_size or (
            include_remainder and self._pending_audio
        ):
            size = min(chunk_size, len(self._pending_audio))
            payload = bytes(self._pending_audio[:size])
            await client.send_bytes(payload)
            del self._pending_audio[:size]
            self._record_sent_audio(size)
            sent_bytes += size
        if not self._pending_audio:
            self._pending_session_id = None
        return sent_bytes

    def _record_sent_audio(self, size: int) -> None:
        before = self._audio_duration_ms(self._sent_audio_bytes)
        self._sent_audio_bytes += size
        self.audio_timeline.add_user_audio(
            self._audio_duration_ms(self._sent_audio_bytes) - before
        )

    def _record_dropped_audio(self, size: int) -> None:
        before = self._audio_duration_ms(self._dropped_audio_bytes)
        self._dropped_audio_bytes += size
        self.audio_timeline.add_dropped_audio(
            self._audio_duration_ms(self._dropped_audio_bytes) - before
        )

    def _discard_pending_audio(self) -> None:
        if self._pending_audio:
            self._record_dropped_audio(len(self._pending_audio))
            self._pending_audio.clear()
        self._pending_session_id = None

    def _discard_pending_for_session(self, session_id: str | None) -> None:
        if session_id is not None:
            session_id = str(session_id)
        if self._pending_audio and self._pending_session_id != session_id:
            self._discard_pending_audio()

    def _discard_buffered_frames(self) -> None:
        while not self.buffered_frames.empty():
            frame = self.buffered_frames.get_nowait()
            self._record_dropped_audio(len(frame.get_buf()))
        self.buffered_frames_size = 0
        self._buffered_session = None

    def _requeue_buffered_frames(self) -> None:
        replay: list[AudioFrame] = []
        while not self.buffered_frames.empty():
            replay.append(self.buffered_frames.get_nowait())
        session = self._buffered_session
        while not self.audio_frames_queue.empty():
            frame = self.audio_frames_queue.get_nowait()
            frame_session = self._frame_session_id(frame)
            if frame_session is None:
                frame_session = session
            if replay and frame_session != session:
                for dropped in replay:
                    self._record_dropped_audio(len(dropped.get_buf()))
                replay = []
            session = frame_session
            replay.append(frame)
        if replay:
            self._audio_queue_drained.clear()
        for frame in replay:
            self.audio_frames_queue.put_nowait(frame)
        if session is not None:
            # Connection metrics are emitted before the replay queue is
            # consumed. Promote the queued session now so those metrics carry
            # the same session_id as the audio that opened this connection.
            self.session_id = session
        self.buffered_frames_size = 0
        self._buffered_session = None

    @staticmethod
    def _frame_session_id(frame: AudioFrame) -> str | None:
        raw_metadata, _ = frame.get_property_to_json("metadata")
        if not raw_metadata:
            return None
        try:
            metadata = json.loads(raw_metadata)
        except (TypeError, json.JSONDecodeError):
            return None
        if not isinstance(metadata, dict) or metadata.get("session_id") is None:
            return None
        return str(metadata["session_id"])

    async def _send_pending_vendor_metrics(
        self, epoch: int, session_id: str | None
    ) -> None:
        if session_id is None:
            return
        session_id = str(session_id)
        async with self._swap_lock:
            pending = self._pending_vendor_metrics
            if (
                self.stopped
                or epoch != self._connection_epoch
                or pending is None
                or pending[0] != epoch
                or not self.is_connected()
            ):
                return
            self._pending_vendor_metrics = None
            async with self._metadata_lock:
                previous_session = self.session_id
                self.session_id = session_id
                try:
                    await self.send_vendor_metrics(pending[1])
                except Exception:
                    if epoch == self._connection_epoch:
                        self._pending_vendor_metrics = pending
                    raise
                finally:
                    self.session_id = previous_session

    @override
    async def on_data(self, ten_env: AsyncTenEnv, data: Data) -> None:
        if data.get_name() != "asr_finalize":
            await super().on_data(ten_env, data)
            return

        raw_metadata, _ = data.get_property_to_json("metadata")
        try:
            metadata = json.loads(raw_metadata) if raw_metadata else {}
        except json.JSONDecodeError:
            metadata = {}
        if not isinstance(metadata, dict):
            metadata = {}

        async with self._finalize_lock:
            async with self._ingress_lock:
                if self.connection_status == ModuleConnectionStatus.CONNECTING:
                    async with self._connection_lock:
                        pass
                elif (
                    not self.is_connected()
                    and self._connection_requested
                    and not self._connection_disabled()
                ):
                    await self._ensure_connection()
                if self.is_connected():
                    self._requeue_buffered_frames()
                while not self.stopped and not self.audio_frames_queue.empty():
                    self._audio_queue_drained.clear()
                    await self._audio_queue_drained.wait()
                if self.stopped:
                    return
                async with self._input_lock:
                    self._finalize_context = copy.deepcopy(metadata)
                    try:
                        await super().on_data(ten_env, data)
                    finally:
                        self._finalize_context = None
                        self.last_finalize_time = None

    @override
    async def finalize(self, session_id: str | None) -> None:
        context = copy.deepcopy(self._finalize_context or self.metadata or {})
        if not isinstance(context, dict):
            context = {}
        finalize_session_id = context.get("session_id", session_id)
        turn_id = self.uuid
        epoch = self._connection_epoch
        sent_eof = False
        acknowledged = False
        failure: YatingClientError | None = None
        self._finalize_active = True
        self._finalize_saw_eof = False
        self._finalize_transport_error_reported = False
        self._finalize_progress.clear()

        try:
            async with self._io_lock:
                self._discard_pending_for_session(finalize_session_id)
                if self.is_connected() and epoch == self._connection_epoch:
                    await self._flush_pending_locked(include_remainder=True)
                    client = self.client
                    assert client is not None
                    await client.send_bytes(b"")
                    sent_eof = True
            if sent_eof:
                acknowledged = await self._wait_for_finalize(epoch)
                if not acknowledged:
                    if self.is_connected():
                        failure = YatingClientError(
                            "finalize_timeout",
                            "Timed out waiting for Yating final result and EOF",
                            retryable=True,
                        )
                    elif not self._finalize_transport_error_reported:
                        failure = YatingClientError(
                            "finalize_incomplete",
                            "Yating ASR closed before final result and EOF",
                            retryable=True,
                        )
            else:
                failure = YatingClientError(
                    "not_connected",
                    "Yating ASR was disconnected during finalize",
                    retryable=True,
                )
        except asyncio.CancelledError:
            if not self.stopped:
                raise
        except Exception as error:
            failure = client_error(error)
        finally:
            self._finalize_active = False
            self._finalize_progress.set()

        if self.stopped:
            return

        if failure is not None:
            await self._report_error(failure, ModuleErrorCode.NON_FATAL_ERROR)

        closed = await self._close_finalized_connection(epoch)
        if closed:
            if failure is None:
                await self.on_disconnected(message="Yating ASR turn finalized")
            else:
                await self.on_disconnected(
                    code=ModuleErrorCode.NON_FATAL_ERROR.value,
                    message=safe_error(failure),
                    vendor_info=self._vendor_info(failure),
                )

        # Audio not delivered before this turn ended must not leak into the
        # fresh token/WebSocket used by the next turn.
        self._discard_pending_audio()
        self._discard_buffered_frames()

        async with self._metadata_lock:
            previous_metadata, previous_session = self.metadata, self.session_id
            self.metadata = context
            self.session_id = context.get("session_id", self.session_id)
            try:
                if acknowledged and self.last_finalize_time is not None:
                    elapsed = (
                        asyncio.get_running_loop().time()
                        - self.last_finalize_time
                    )
                    await self._send_metrics_ttlw(int(elapsed * 1000))
                    self.last_finalize_time = None
                await self.send_asr_finalize_end()
            finally:
                self.metadata, self.session_id = (
                    previous_metadata,
                    previous_session,
                )

        if self.uuid == turn_id:
            self.uuid = self._get_uuid()
        self.first_audio_time = None
        self.ttfw_sent = False
        self.last_finalize_time = None
        self._turn_saw_result = False
        self._turn_saw_final = False
        self._last_partial_text = ""
        self._last_final_key = None
        self._utterance_metadata = None
        self._final_cursor_ms = max(
            self._final_cursor_ms,
            self.audio_timeline.get_total_user_audio_duration(),
        )

        # A Yating token can be used by only one WebSocket. Reconnect lazily
        # when the next audio frame arrives instead of consuming a new token
        # for a turn that may never start.

    async def _wait_for_finalize(self, epoch: int) -> bool:
        assert self.config is not None
        deadline = (
            asyncio.get_running_loop().time()
            + self.config.finalize_timeout_ms / 1000
        )
        while not self.stopped:
            if self._finalize_acknowledged():
                return True
            if epoch != self._connection_epoch or not self.is_connected():
                return False
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                return False
            self._finalize_progress.clear()
            if self._finalize_acknowledged():
                return True
            try:
                await asyncio.wait_for(
                    self._finalize_progress.wait(), timeout=remaining
                )
            except asyncio.TimeoutError:
                return False
        return False

    def _finalize_acknowledged(self) -> bool:
        return self._finalize_saw_eof and (
            not self._turn_saw_result or self._turn_saw_final
        )

    async def _close_finalized_connection(self, epoch: int) -> bool:
        async with self._swap_lock:
            if epoch != self._connection_epoch or self.client is None:
                return False
            await self._drop_active_locked()
            return True

    async def _listen(self, client: YatingASRClient, epoch: int) -> None:
        error: YatingClientError | None = None
        normal_close = False
        try:
            while (
                not self.stopped
                and epoch == self._connection_epoch
                and self.client is client
            ):
                event = await client.receive_event()
                await self._on_vendor_event(event, epoch)
        except asyncio.CancelledError:
            return
        except YatingConnectionClosed as caught:
            error = caught
            normal_close = caught.normal
        except Exception as caught:
            error = client_error(caught)
        finally:
            if self._finalize_active:
                self._finalize_progress.set()
            if (
                not self.stopped
                and epoch == self._connection_epoch
                and self.client is client
            ):
                await self._lose_connection(
                    None if normal_close else error, epoch
                )

    async def _on_vendor_event(self, event: dict[str, Any], epoch: int) -> None:
        if self.stopped or epoch != self._connection_epoch:
            return
        if event.get("status") == "error":
            raise YatingClientError(
                "pipeline_error",
                str(event.get("detail") or "Yating ASR returned an error"),
                retryable=False,
            )
        pipe = event.get("pipe")
        if not isinstance(pipe, dict):
            return

        state = pipe.get("asr_state")
        if state == "utterance_begin":
            self._utterance_metadata = copy.deepcopy(self.metadata or {})

        sentence = pipe.get("asr_sentence")
        final = pipe.get("asr_final") is True
        if isinstance(sentence, str) and sentence.strip():
            await self._send_transcript(pipe, sentence, final, epoch)

        # The official SDK handles sentence/final before EOF on the same
        # message. Keep the same order so finalize never wins that race.
        if pipe.get("asr_eof") is True:
            self._finalize_saw_eof = True
            self._finalize_progress.set()

        if state == "utterance_end":
            self._last_partial_text = ""
            self._utterance_metadata = None

    async def _send_transcript(
        self,
        pipe: dict[str, Any],
        sentence: str,
        final: bool,
        epoch: int,
    ) -> None:
        if self.stopped or epoch != self._connection_epoch:
            return
        begin_seconds = _number(pipe.get("asr_begin_time"))
        end_seconds = _number(pipe.get("asr_end_time"))
        final_key = (sentence, begin_seconds, end_seconds)
        if not final and sentence == self._last_partial_text:
            return
        if final and final_key == self._last_final_key:
            return
        self._turn_saw_result = True

        origin = self._connection_origin_ms
        start_ms = self._final_cursor_ms
        if begin_seconds is not None:
            start_ms = self._map_vendor_timestamp(
                origin + max(0, round(begin_seconds * 1000))
            )
        end_ms = self.audio_timeline.get_total_user_audio_duration()
        if end_seconds is not None:
            end_ms = self._map_vendor_timestamp(
                origin + max(0, round(end_seconds * 1000))
            )
        end_ms = max(start_ms, end_ms)
        words = self._parse_words(pipe, origin, final)

        metadata = copy.deepcopy(
            self._utterance_metadata
            or self._finalize_context
            or self.metadata
            or {}
        )
        if not isinstance(metadata, dict):
            metadata = {}
        info = metadata.setdefault("asr_info", {})
        if not isinstance(info, dict):
            info = metadata["asr_info"] = {}
        assert self.config is not None
        info.update(
            {
                "vendor": self.vendor(),
                "pipeline": self.config.pipeline,
                "locked": False,
            }
        )
        confidence = _number(pipe.get("asr_confidence"))
        if confidence is not None:
            info["confidence"] = confidence

        async with self._metadata_lock:
            if self.stopped or epoch != self._connection_epoch:
                return
            previous_metadata, previous_session = self.metadata, self.session_id
            self.metadata = metadata
            if metadata.get("session_id") is not None:
                self.session_id = str(metadata["session_id"])
            try:
                await self.send_asr_result(
                    ASRResult(
                        text=sentence,
                        final=final,
                        start_ms=start_ms,
                        duration_ms=max(0, end_ms - start_ms),
                        language=self.config.language,
                        words=words,
                        metadata=copy.deepcopy(metadata),
                    )
                )
            finally:
                self.metadata, self.session_id = (
                    previous_metadata,
                    previous_session,
                )

        if final:
            self._turn_saw_final = True
            self._last_final_key = final_key
            self._last_partial_text = ""
            self._final_cursor_ms = max(self._final_cursor_ms, end_ms)
            self._finalize_progress.set()
        else:
            self._last_partial_text = sentence

    def _parse_words(
        self, pipe: dict[str, Any], origin: int, final: bool
    ) -> list[ASRWord]:
        raw_words = pipe.get("asr_word_time_stamp")
        if not isinstance(raw_words, list):
            return []
        words: list[ASRWord] = []
        for item in raw_words:
            parsed = _parse_word(item)
            if parsed is None:
                continue
            text, start_seconds, end_seconds = parsed
            vendor_start = origin + max(0, round(start_seconds * 1000))
            vendor_end = origin + max(0, round(end_seconds * 1000))
            start_ms = self._map_vendor_timestamp(vendor_start)
            end_ms = self._map_vendor_timestamp(vendor_end)
            words.append(
                ASRWord(
                    word=text,
                    start_ms=start_ms,
                    duration_ms=max(0, end_ms - start_ms),
                    stable=final,
                )
            )
        return words

    async def _lose_connection(
        self, error: YatingClientError | None, epoch: int
    ) -> None:
        async with self._swap_lock:
            if epoch != self._connection_epoch:
                return
            await self._drop_active_locked()
        if error is not None:
            code = (
                ModuleErrorCode.NON_FATAL_ERROR
                if error.retryable
                else ModuleErrorCode.FATAL_ERROR
            )
            if code == ModuleErrorCode.FATAL_ERROR:
                self._permanent_error = error
            await self._report_error(error, code)
            await self.on_disconnected(
                code=code.value,
                message=safe_error(error),
                vendor_info=self._vendor_info(error),
            )
            if self._finalize_active:
                self._finalize_transport_error_reported = True
        else:
            await self.on_disconnected(message="Yating ASR session closed")
        if self._finalize_active:
            self._finalize_progress.set()
        else:
            self._schedule_reconnect()

    async def _report_connection_failure(
        self, error: YatingClientError
    ) -> None:
        fatal = not error.retryable
        code = (
            ModuleErrorCode.FATAL_ERROR
            if fatal
            else ModuleErrorCode.NON_FATAL_ERROR
        )
        if fatal:
            self._permanent_error = error
        await self._report_error(error, code)
        await self.on_disconnected(
            code=code.value,
            message=safe_error(error),
            vendor_info=self._vendor_info(error),
        )
        if not fatal and not self._finalize_active:
            self._schedule_reconnect()

    async def _report_error(
        self, error: YatingClientError, code: ModuleErrorCode
    ) -> None:
        message = safe_error(error)
        self.ten_env.log_error(
            f"vendor_error: code={error.code}, message={message}",
            category=LOG_CATEGORY_VENDOR,
        )
        await self.send_asr_error(
            ModuleError(
                module="asr",
                code=code.value,
                message=message,
                vendor_info=self._vendor_info(error),
            )
        )

    def _vendor_info(self, error: YatingClientError) -> ModuleErrorVendorInfo:
        return ModuleErrorVendorInfo(
            vendor=self.vendor(),
            code=error.code,
            message=safe_error(error),
        )

    def _schedule_reconnect(self, *, immediate: bool = False) -> None:
        if self._connection_disabled():
            return
        if self._reconnect_task is not None and not self._reconnect_task.done():
            return
        self._reconnect_task = asyncio.create_task(
            self._reconnect(immediate=immediate)
        )

    async def _reconnect(self, *, immediate: bool) -> None:
        first = True
        while not self._connection_disabled() and not self.is_connected():
            config = self.config
            if config is None:
                return
            if (
                config.max_reconnect_attempts
                and self._reconnect_attempt >= config.max_reconnect_attempts
            ):
                error = YatingClientError(
                    "retry_exhausted",
                    "Yating ASR reconnect attempts exhausted",
                    retryable=False,
                )
                self._permanent_error = error
                await self._report_error(error, ModuleErrorCode.FATAL_ERROR)
                await self.on_disconnected(
                    code=ModuleErrorCode.FATAL_ERROR.value,
                    message=safe_error(error),
                    vendor_info=self._vendor_info(error),
                )
                return
            if not (first and immediate):
                delay_ms = min(
                    config.reconnect_initial_delay_ms
                    * (2 ** min(self._reconnect_attempt, 16)),
                    config.reconnect_max_delay_ms,
                )
                await asyncio.sleep(delay_ms / 1000)
            first = False
            if self._connection_disabled() or self.is_connected():
                return
            self._reconnect_attempt += 1
            await self._ensure_connection()

    async def _drop_active_locked(self) -> None:
        client, self.client = self.client, None
        self._pending_vendor_metrics = None
        self._connection_epoch += 1
        task, self._listener_task = self._listener_task, None
        if task is not None and task is not asyncio.current_task():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        if client is not None:
            async with self._io_lock:
                await client.close()

    async def _start_dumper(self) -> None:
        if (
            self.config is None
            or not self.config.dump
            or self.audio_dumper is not None
        ):
            return
        dump_path = Path(self.config.dump_path)
        if dump_path.suffix.lower() != ".pcm":
            dump_path = dump_path / "yating_asr_input.pcm"
        dump_path.parent.mkdir(parents=True, exist_ok=True)
        self.audio_dumper = Dumper(str(dump_path))
        await self.audio_dumper.start()

    async def _stop_dumper(self) -> None:
        dumper, self.audio_dumper = self.audio_dumper, None
        if dumper is not None:
            await dumper.stop()

    def _audio_duration_ms(self, byte_count: int) -> int:
        return byte_count * 1000 // (SAMPLE_RATE * CHANNELS * SAMPLE_WIDTH)

    def _provider_audio_duration_ms(self) -> int:
        return (
            self.audio_timeline.total_user_audio_duration
            + self.audio_timeline.total_silence_audio_duration
        )

    def _map_vendor_timestamp(self, vendor_time_ms: int) -> int:
        # Yating can round its last sentence/word timestamp a few milliseconds
        # beyond the PCM duration. Clamp only the mapping input; the original
        # transcript and timing order remain unchanged.
        provider_duration_ms = self._provider_audio_duration_ms()
        return self.audio_timeline.get_audio_duration_before_time(
            min(vendor_time_ms, provider_duration_ms)
        )


def _number(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number < 0:
        return None
    return number


def _parse_word(item: Any) -> tuple[str, float, float] | None:
    if isinstance(item, (list, tuple)) and len(item) >= 3:
        text = str(item[0])
        start = _number(item[1])
        end = _number(item[2])
    elif isinstance(item, dict):
        text = str(
            item.get("word") or item.get("text") or item.get("token") or ""
        )
        start = _first_number(
            item,
            "start",
            "begin",
            "start_time",
            "begin_time",
            "word_begin_time",
        )
        end = _first_number(
            item,
            "end",
            "end_time",
            "word_end_time",
        )
    else:
        return None
    if not text or start is None or end is None or end < start:
        return None
    return text, start, end


def _first_number(values: dict[str, Any], *keys: str) -> float | None:
    for key in keys:
        if key in values:
            number = _number(values[key])
            if number is not None:
                return number
    return None
