#
# This file is part of TEN Framework, an open source project.
# Licensed under the Apache License, Version 2.0.
# See the LICENSE file for more information.
#
import asyncio
import copy
import json
import re
import time
from pathlib import Path
from typing import Any

from ten_ai_base.asr import (
    ASRBufferConfig,
    ASRBufferConfigModeDiscard,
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
    LATE_COMMIT_CONTEXT,
    SpekoASRClient,
    SpekoCommitTimeout,
    SpekoContinuationError,
    SpekoRouterError,
)
from .config import SpekoASRConfig, safe_error, safe_url
from .continuation import DialCancelled
from .continuation_compat import GatewayError
from .stream import ContinuingStream

# Disconnected audio stays in memory; bound it for high-rate input.
MAX_BUFFER_BYTES = 10 * 1024 * 1024
# Router-supplied identifiers are logged only when they look like one.
_SAFE_FIELD = re.compile(r"[A-Za-z0-9_.:/-]{1,128}")
# Route fields reported, and the shape their values must have: lowercase
# words of up to 12 letters or digits joined by - _ . or /, such as deepgram,
# nova-3, gpt-4o-transcribe or us-east-1. Keys, mixed case and long runs, the
# shapes of API keys and tokens, are replaced by ROUTE_PLACEHOLDER.
_ROUTE_KEYS = ("provider", "model", "region", "attempt_id")
_ROUTE_VALUE = re.compile(r"[a-z0-9]{1,12}(?:[-_./][a-z0-9]{1,12}){0,5}")
ROUTE_PLACEHOLDER = "redacted"
# Leading words of API keys and tokens (sk_..., ghp_..., xoxb-..., eyJ...).
_SECRET_PREFIX = re.compile(
    r"(?:sk|pk|rk|ak|ghp|gho|ghs|ghu|xox[a-z]?|eyj|key|token|secret|bearer"
    r"|api|auth|pat)(?:[-_./]|$)"
)
# Ended TEN sessions remembered, so their late finalizes commit nothing.
MAX_ENDED_SESSIONS = 64


def _has_stream(client: Any) -> bool:
    """The client's session is a stream, continuing or run as plain: its
    ledger alone says what audio was sent, once."""
    return isinstance(getattr(client, "stream", None), ContinuingStream)


def _continuing(client: Any) -> bool:
    """A continuing stream carries the client's session, and it continues a
    drop. A stream that would end as a plain session ("auto" before
    covered_ms) is run as one: the plain path keeps its turns."""
    stream = getattr(client, "stream", None)
    return isinstance(stream, ContinuingStream) and not stream.ends_like_plain


def _safe_field(value: Any) -> str:
    text = str(value) if value is not None else ""
    if not text:
        return ""
    return text if _SAFE_FIELD.fullmatch(text) else "invalid"


def _safe_route(route: Any) -> dict[str, str]:
    """The Router's route reduced to known fields of known shapes: it is
    logged and reported in vendor metadata on every error."""
    if not isinstance(route, dict):
        return {}
    safe = {}
    for key in _ROUTE_KEYS:
        value = route.get(key)
        if value is None or value == "":
            continue
        text = str(value)
        known = (
            isinstance(value, str)
            and _ROUTE_VALUE.fullmatch(text) is not None
            and not _SECRET_PREFIX.match(text)
        )
        safe[key] = text if known else ROUTE_PLACEHOLDER
    return safe


FATAL_ROUTER_CODES = frozenset(
    {
        "authentication_failed",
        "insufficient_credit",
        "route_not_found",
        "capability_unsupported",
        "retry_exhausted",
    }
)


class SpekoASRExtension(AsyncASRBaseExtension):
    # Backoff before each reconnect attempt; later attempts reuse the last.
    RECONNECT_DELAYS = (0.5, 1.0, 2.0, 4.0)

    def __init__(self, name: str) -> None:
        super().__init__(name)
        self.config: SpekoASRConfig | None = None
        self.client: SpekoASRClient | None = None
        self.audio_dumper: Dumper | None = None
        self._init_failed = False
        self._connect_started_at = 0.0
        self._total_audio_bytes = 0
        self._sent_audio_bytes = 0
        self._dropped_audio_bytes = 0
        self._final_cursor_ms = 0
        self._provider_origin_ms = 0
        self._commit_boundary_ms: int | None = None
        self._permanent_error: SpekoRouterError | None = None
        self._reconnect_task: asyncio.Task[None] | None = None
        self._commit_task: asyncio.Task[None] | None = None
        self._reconnect_attempts = 0
        self._connection_epoch = 0
        self._retired_clients: list[SpekoASRClient] = []
        self._route: dict[str, Any] = {}
        # Session of the frames held while disconnected; one session at a time.
        self._buffered_session: str | None = None
        # Base _connection_lock -> swap -> I/O. Callbacks never acquire these
        # locks: connect/close/commit may themselves be awaiting a callback.
        self._swap_lock = asyncio.Lock()
        self._io_lock = asyncio.Lock()
        # Serialize ingress metadata with finalize, but allow transcript
        # callbacks while finalize is awaiting the vendor acknowledgement.
        self._input_lock = asyncio.Lock()
        self._metadata_lock = asyncio.Lock()
        self._ingress_lock = asyncio.Lock()
        self._audio_queue_drained = asyncio.Event()
        self._audio_queue_drained.set()
        self._finalize_context: dict[str, Any] | None = None
        # The TEN session of the last frame consumed. On a continuing stream
        # its change finishes the stream: a stream carries one session.
        self._frame_session: str | None = None
        # TEN sessions whose frames were followed by another session's, most
        # recent last: their late finalizes commit nothing.
        self._ended_sessions: dict[str, None] = {}

    @override
    def vendor(self) -> str:
        return "speko"

    @override
    def vendor_metadata(self) -> dict[str, Any]:
        if self.config is None:
            return {}
        metadata: dict[str, Any] = {
            "key": self.config.api_key,
            "language": self.config.language,
            "base_url": safe_url(self.config.base_url),
            "routing": self.config.routing,
        }
        if self._route:
            metadata["route"] = self._route
            metadata["model"] = self._route.get("model", "")
        return {key: value for key, value in metadata.items() if value}

    @override
    async def on_init(self, ten_env: AsyncTenEnv) -> None:
        await super().on_init(ten_env)
        try:
            config_json, error = await ten_env.get_property_to_json("")
            if error:
                raise ValueError("Failed to read configuration")
            self.config = SpekoASRConfig.model_validate_json(config_json)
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
                f"invalid property: {message}", category=LOG_CATEGORY_KEY_POINT
            )
            await self.send_asr_error(
                ModuleError(
                    module="asr",
                    code=ModuleErrorCode.FATAL_ERROR.value,
                    message=message,
                )
            )

    @override
    async def _ensure_connection(self) -> None:
        # The base's start_connection wrapper emits connecting, so check the
        # latch before it and again under the lock: a caller queued behind a
        # handshake that just failed fatally must not report that failure twice.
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
        async with self._swap_lock:
            if self._connection_disabled():
                await self.on_disconnected(
                    code=ModuleErrorCode.FATAL_ERROR.value,
                    message="Speko ASR connection is disabled",
                )
                return
            if self.config is None:
                self._init_failed = True
                await self.on_disconnected(
                    code=ModuleErrorCode.FATAL_ERROR.value,
                    message="Speko ASR is not configured",
                )
                return
            # Detach before waiting for sends/close. A retired listener cannot
            # change state or report results belonging to a newer generation.
            self._detach_client()
            await self._close_retired_clients()
            self._provider_origin_ms = self._vendor_audio_duration()
            self._commit_boundary_ms = None
            self._final_cursor_ms = (
                self.audio_timeline.get_total_user_audio_duration()
            )
            self._connect_started_at = time.monotonic()
            epoch = self._connection_epoch

            async def on_event(event: dict[str, Any]) -> None:
                if epoch == self._connection_epoch and not self.stopped:
                    await self._on_router_event(event)

            async def on_disconnect(error: SpekoRouterError | None) -> None:
                if epoch == self._connection_epoch and not self.stopped:
                    await self._on_router_disconnect(error)

            client = SpekoASRClient(
                api_key=self.config.api_key,
                base_url=self.config.base_url,
                configure=self._configure_frame(),
                ready_timeout_sec=self.config.ready_timeout_sec,
                finalize_timeout_sec=self.config.finalize_timeout_sec,
                on_event=on_event,
                on_disconnect=on_disconnect,
                continuation=self.config.continuation,
                before_redial=self._before_redial,
                sample_rate=self.config.sample_rate,
                channels=self.config.channels,
            )
            # Where this client's stream starts on the provider timeline.
            client.origin_ms = self._provider_origin_ms
            client.refused_bytes = 0
            self.client = client
            try:
                await client.connect()
            except asyncio.CancelledError:
                self._detach_client()
                await self._close_retired_clients()
                raise
            except Exception as error:
                await self._reset_connection(
                    self._router_error(error), epoch, setup=True
                )
                # The failed handshake has no live socket; release it now so
                # a fatal setup error leaves nothing for a cleanup task.
                await self._close_retired_clients()

    def _detach_client(self) -> None:
        self._connection_epoch += 1
        client, self.client = self.client, None
        if client is not None:
            # Before any wait for its locks: a retired client never redials.
            client.stop_redials()
            self._retired_clients.append(client)

    async def _close_retired_clients(self, *, drain: bool = False) -> None:
        # Caller owns swap. Waiting for an active send/finalize here is safe;
        # failure reporting never asks for swap while holding the I/O lock.
        async with self._io_lock:
            while self._retired_clients:
                client = self._retired_clients.pop(0)
                try:
                    await client.close(drain=drain)
                    if _continuing(client):
                        await self._account_stream(client)
                    if (
                        drain
                        and isinstance(client.usage, dict)
                        and client.usage
                    ):
                        await self.send_vendor_metrics({"usage": client.usage})
                except asyncio.CancelledError:
                    # Shutdown takes over cancelled recovery and must finish
                    # closing this client before dropping its ownership.
                    self._retired_clients.insert(0, client)
                    raise
                except Exception as error:
                    self.ten_env.log_debug(
                        f"Retired Speko session cleanup: {safe_error(error)}"
                    )

    @override
    def is_connected(self) -> bool:
        return (
            not self.stopped
            and self.client is not None
            and self.client.is_ready
        )

    @override
    async def stop_connection(self) -> None:
        if self._commit_task is not None:
            self._commit_task.cancel()
        task, self._reconnect_task = self._reconnect_task, None
        if task is not None and task is not asyncio.current_task():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        if self._commit_task is not None:
            self._commit_task.cancel()
        self._detach_client()
        async with self._swap_lock:
            await self._close_retired_clients(drain=True)

    @override
    async def on_stop(self, ten_env: AsyncTenEnv) -> None:
        self.stopped = True
        self._audio_queue_drained.set()
        try:
            await super().on_stop(ten_env)
        finally:
            await self._stop_dumper()

    @override
    async def on_deinit(self, ten_env: AsyncTenEnv) -> None:
        self.stopped = True
        self._audio_queue_drained.set()
        try:
            await self.stop_connection()
        finally:
            await self._stop_dumper()
            await super().on_deinit(ten_env)

    async def _stop_dumper(self) -> None:
        dumper, self.audio_dumper = self.audio_dumper, None
        if dumper is not None:
            await dumper.stop()

    @override
    def input_audio_sample_rate(self) -> int:
        return self.config.sample_rate if self.config else 16000

    @override
    def input_audio_channels(self) -> int:
        return self.config.channels if self.config else 1

    @override
    def buffer_strategy(self) -> ASRBufferConfig:
        if self.config is None or self.config.buffer_duration_ms == 0:
            return ASRBufferConfigModeDiscard()
        # Overflow drops the oldest frames, recorded as dropped audio.
        return ASRBufferConfigModeKeep(
            byte_limit=min(
                MAX_BUFFER_BYTES,
                self.input_audio_sample_rate()
                * self.input_audio_channels()
                * self.input_audio_sample_width()
                * self.config.buffer_duration_ms
                // 1000,
            )
        )

    @override
    async def on_audio_frame(
        self, ten_env: AsyncTenEnv, frame: AudioFrame
    ) -> None:
        async with self._ingress_lock:
            await self._enqueue_audio_frame(ten_env, frame)

    async def _enqueue_audio_frame(
        self, ten_env: AsyncTenEnv, frame: AudioFrame
    ) -> None:
        if self.stopped:
            return
        # Dump original ingress once, including buffered/dropped input. Replaying
        # the base queue must not duplicate bytes in this raw-input dump.
        if self.audio_dumper is not None:
            await self.audio_dumper.push_bytes(bytes(frame.get_buf()))
        # Before the first requested connection (on_start with auto_connect, or
        # trigger_connect), audio only buffers: a retry scheduled now would race
        # that handshake and spend retry budget on it.
        if (
            not self.is_connected()
            and self.connection_status != ModuleConnectionStatus.CONNECTING
            and self._connection_requested
        ):
            self._schedule_reconnect()
        self._audio_queue_drained.clear()
        await super().on_audio_frame(ten_env, frame)

    async def _handle_audio_frame(
        self, ten_env: AsyncTenEnv, frame: AudioFrame
    ) -> None:
        try:
            await self._consume_audio_frame(ten_env, frame)
        finally:
            if self.audio_frames_queue.empty():
                self._audio_queue_drained.set()

    async def _consume_audio_frame(
        self, ten_env: AsyncTenEnv, frame: AudioFrame
    ) -> None:
        # Coupled to TEN's serialized consumer so metadata cannot change during
        # a finalize handshake. Keep all base buffering/TTFW accounting intact.
        async with self._input_lock:
            # Before metadata moves to the frame's session: the ending
            # stream's last results report under the session they belong to.
            await self._end_stream_on_session_change(frame)
            async with self._metadata_lock:
                if self.stopped:
                    return
                if not self.is_connected():
                    size = len(frame.get_buf())
                    policy = self.buffer_strategy()
                    session = self._frame_session_id(frame)
                    if session is None:
                        session = (
                            self._buffered_session
                            if not self.buffered_frames.empty()
                            else self.session_id
                        )
                    if (
                        not self.buffered_frames.empty()
                        and session != self._buffered_session
                    ):
                        # One Router stream carries the replay: an earlier
                        # session's audio must not merge into this one's turn.
                        self._drop_buffered_frames()
                    self._buffered_session = session
                    if isinstance(policy, ASRBufferConfigModeDiscard):
                        self._record_dropped_audio(size)
                        return
                    if size > policy.byte_limit:
                        self._record_dropped_audio(size)
                        return
                    while self.buffered_frames_size + size > policy.byte_limit:
                        if self.buffered_frames.empty():
                            break
                        dropped = self.buffered_frames.get_nowait()
                        dropped_size = len(dropped.get_buf())
                        self.buffered_frames_size -= dropped_size
                        self._record_dropped_audio(dropped_size)
                await super()._handle_audio_frame(ten_env, frame)

    async def _end_stream_on_session_change(self, frame: AudioFrame) -> None:
        """A continuing stream carries one TEN session. When the frames'
        session_id changes, the stream is finished normally (its last results
        report under the session they belong to) and the next session starts
        a fresh stream with its own result ids and reconnect budget."""
        session = self._frame_session_id(frame)
        if self.stopped or session is None:
            return
        previous, self._frame_session = self._frame_session, session
        if previous is None or previous == session:
            return
        if self.config is None or not self.config.continuation:
            return
        self._ended_sessions.pop(session, None)
        self._ended_sessions[previous] = None
        while len(self._ended_sessions) > MAX_ENDED_SESSIONS:
            del self._ended_sessions[next(iter(self._ended_sessions))]
        client = self.client
        finished = False
        if client is not None and _continuing(client):
            async with self._swap_lock:
                if client is self.client:
                    async with self._io_lock:
                        # Still the current client: what it reports while
                        # draining is the old session's.
                        await client.close(drain=True)
                    self._detach_client()
                    await self._close_retired_clients()
                    finished = True
        # The new session has its own result ids and reconnect budget, and
        # its connection is reported under it.
        self._reconnect_attempts = 0
        metadata = self._frame_metadata(frame)
        async with self._metadata_lock:
            self.uuid = self._get_uuid()
            self.metadata = metadata
            self.session_id = session
        if finished:
            await self._ensure_connection()

    async def _account_stream(self, client: SpekoASRClient) -> None:
        """A closed continuing stream's last account: audio a provider got is
        sent, audio it never got is dropped, and audio no final closed, when
        the Router did not end the stream with session.closed, is one
        non-fatal session_gap. No gap after a stop or a fatal error."""
        assert _continuing(client)
        ledger = client.stream.ledger
        self._add_sent_bytes(ledger.take_sent())
        lost = ledger.lost_ms()
        refused, client.refused_bytes = client.refused_bytes, 0
        if refused:
            # Frames it refused follow its audio on the timeline: lost too.
            end = ledger.ms(ledger.accepted + refused)
            lost = (lost[0] if lost else ledger.ms(ledger.accepted), end)
        span = None
        if client.stream.ends_like_plain:
            # Ended as a plain session ("auto" before covered_ms): no gap, as
            # the plain path reports none.
            lost = None
        if lost is not None and not self.stopped and not self._permanent_error:
            span = (
                self._real_ms(client.origin_ms + lost[0], start=True),
                self._real_ms(client.origin_ms + lost[1]),
            )
        self._record_dropped_audio(ledger.unsent() + refused)
        if span is not None and lost is not None:
            await self._send_gap(span[0], span[1], lost[0], lost[1], ended=True)

    @staticmethod
    def _frame_metadata(frame: AudioFrame) -> dict[str, Any]:
        raw, _ = frame.get_property_to_json("metadata")
        try:
            metadata = json.loads(raw) if raw else None
        except ValueError:
            return {}
        return metadata if isinstance(metadata, dict) else {}

    def _drop_buffered_frames(self) -> None:
        dropped = []
        while not self.buffered_frames.empty():
            dropped.append(self.buffered_frames.get_nowait())
        self._record_dropped_frames(dropped)
        self.buffered_frames_size = 0
        self._buffered_session = None

    def _record_dropped_frames(self, frames: list[AudioFrame]) -> None:
        for frame in frames:
            self._record_dropped_audio(len(frame.get_buf()))

    @staticmethod
    def _frame_session_id(frame: AudioFrame) -> str | None:
        raw, _ = frame.get_property_to_json("metadata")
        try:
            metadata = json.loads(raw) if raw else None
        except ValueError:
            return None
        if (
            isinstance(metadata, dict)
            and metadata.get("session_id") is not None
        ):
            return str(metadata["session_id"])
        return None

    def _record_dropped_audio(self, size: int) -> None:
        before = self._audio_duration_ms(self._dropped_audio_bytes)
        self._dropped_audio_bytes += size
        self.audio_timeline.add_dropped_audio(
            self._audio_duration_ms(self._dropped_audio_bytes) - before
        )

    def _schedule_reconnect(self) -> None:
        if self.stopped or self._init_failed:
            return
        if self._permanent_error and not self._retired_clients:
            return
        if self._reconnect_task is None or self._reconnect_task.done():
            self._reconnect_task = asyncio.create_task(self._reconnect())

    async def _reconnect(self) -> None:
        # 0 (the default) retries until stopped; only a non-retryable error
        # latches. An operator may set a ceiling that latches retry_exhausted.
        limit = self.config.max_reconnect_attempts if self.config else 0
        while True:
            while not limit or self._reconnect_attempts < limit:
                delay = self.RECONNECT_DELAYS[
                    min(
                        self._reconnect_attempts, len(self.RECONNECT_DELAYS) - 1
                    )
                ]
                async with self._swap_lock:
                    await self._close_retired_clients()
                if self._connection_disabled():
                    return
                if self.is_connected():
                    return
                await asyncio.sleep(delay)
                self._reconnect_attempts += 1
                await self._ensure_connection()
                if self.is_connected():
                    return
            async with self._swap_lock:
                await self._close_retired_clients()
            if self._reconnect_attempts < limit and not self.is_connected():
                # A new TEN session reset the budget during the cleanup: its
                # attempts are its own.
                continue
            break
        if not self.stopped and self._permanent_error is None:
            self._permanent_error = SpekoRouterError(
                "retry_exhausted", "Speko ASR reconnect attempts exhausted"
            )
            await self._report_router_error(
                self._permanent_error, ModuleErrorCode.FATAL_ERROR
            )

    async def _before_redial(self) -> None:
        """The reconnect policy for a continuing stream's own redials: the
        same attempt count, backoff and ceiling as _reconnect, so continuing
        and starting over share one budget."""
        epoch = self._connection_epoch
        limit = self.config.max_reconnect_attempts if self.config else 0
        if limit and self._reconnect_attempts >= limit:
            raise GatewayError(
                "Speko ASR reconnect attempts exhausted",
                code="retry_exhausted",
                retryable=False,
            )
        await asyncio.sleep(
            self.RECONNECT_DELAYS[
                min(self._reconnect_attempts, len(self.RECONNECT_DELAYS) - 1)
            ]
        )
        if self.stopped or epoch != self._connection_epoch:
            # Replaced or stopped during the backoff: no redial, no attempt.
            raise DialCancelled()
        self._reconnect_attempts += 1

    @override
    async def send_audio(
        self, frame: AudioFrame, session_id: str | None
    ) -> bool:
        del session_id
        error = None
        epoch = self._connection_epoch
        buffer = frame.lock_buf()
        try:
            audio = bytes(buffer)
            async with self._io_lock:
                if not self.is_connected():
                    return False
                client = self.client
                assert client is not None
                if _has_stream(client):
                    try:
                        await client.send_audio(audio)
                    except Exception:
                        # Never accepted: dropped once the stream closes.
                        client.refused_bytes += len(audio)
                        raise
                    if epoch == self._connection_epoch:
                        self._sync_stream(client)
                    return epoch == self._connection_epoch
                await client.send_audio(audio)
                if epoch != self._connection_epoch:
                    return False
                # Compute each increment from cumulative bytes, not separately
                # rounded frame durations (notably for 44.1 kHz input).
                before_ms = self._audio_duration_ms(self._sent_audio_bytes)
                self._sent_audio_bytes += len(audio)
                self._total_audio_bytes += len(audio)
                self.audio_timeline.add_user_audio(
                    self._audio_duration_ms(self._sent_audio_bytes) - before_ms
                )
                return True
        except Exception as caught:
            error = self._router_error(caught)
        finally:
            frame.unlock_buf(buffer)
        if error is not None:
            await self._reset_connection(error, epoch)
        return False

    def _sync_stream(self, client: SpekoASRClient) -> None:
        """Put audio the stream's ledger counts as sent on TEN's timeline."""
        if _has_stream(client):
            self._add_sent_bytes(client.stream.ledger.take_sent())

    def _add_sent_bytes(self, size: int) -> None:
        # Each increment from cumulative bytes, not separately rounded
        # durations (notably for 44.1 kHz input).
        if size <= 0:
            return
        before_ms = self._audio_duration_ms(self._sent_audio_bytes)
        self._sent_audio_bytes += size
        self._total_audio_bytes += size
        self.audio_timeline.add_user_audio(
            self._audio_duration_ms(self._sent_audio_bytes) - before_ms
        )

    @override
    async def on_data(self, ten_env: AsyncTenEnv, data: Data) -> None:
        if data.get_name() != "asr_finalize":
            await super().on_data(ten_env, data)
            return
        raw, _ = data.get_property_to_json("metadata")
        context = json.loads(raw) if raw else {}
        if not isinstance(context, dict):
            context = {}
        # Hold later ingress while previously accepted audio drains through the
        # base consumer. A finalize during the initial handshake must commit
        # that buffered audio after ready, rather than acknowledge it early.
        async with self._ingress_lock:
            if self.connection_status == ModuleConnectionStatus.CONNECTING:
                async with self._connection_lock:
                    pass  # Join the existing owner; do not start another retry.
            while not self.stopped and not self.audio_frames_queue.empty():
                self._audio_queue_drained.clear()
                await self._audio_queue_drained.wait()
            if self.stopped:
                return
            # Lock before the base writes finalize_id/last_finalize_time, also
            # waiting for the consumer's last in-flight send to finish.
            async with self._input_lock:
                self._finalize_context = copy.deepcopy(context)
                try:
                    await super().on_data(ten_env, data)
                finally:
                    self._finalize_context = None
                    self.last_finalize_time = None

    @override
    async def finalize(self, session_id: str | None) -> None:
        del session_id
        error = None
        acknowledged = False
        epoch = self._connection_epoch
        turn_id = self.uuid
        ended = False
        try:
            async with self._io_lock:
                if self._finalizes_ended_session():
                    # Its stream is gone and the current turn is another
                    # session's: leave its audio, commit and result id alone.
                    ended = True
                    return
                if not self.is_connected():
                    # The finalize ends this turn; its held audio must not be
                    # replayed into a later one.
                    self._drop_buffered_frames()
                    return
                client = self.client
                assert client is not None
                if _continuing(client):
                    acknowledged = await self._commit_stream(client)
                    return
                self._commit_task = asyncio.create_task(
                    client.commit(self._result_context())
                )
                try:
                    await self._commit_task
                    acknowledged = True
                except SpekoCommitTimeout as timeout:
                    # Answers carry their commit_id, so a missing one shifts no
                    # later pairing. The session is still usable: complete the
                    # finalize instead of failing. (Without commit ids the
                    # client raises a plain error, and the session is reset.)
                    self.ten_env.log_warn(
                        "Speko ASR commit was not acknowledged: "
                        f"{safe_error(timeout)}",
                        category=LOG_CATEGORY_VENDOR,
                    )
                finally:
                    self._commit_task = None
                if epoch == self._connection_epoch:
                    # Audio is sent only under the I/O lock, held since before
                    # the commit: this is the audio sent before the commit,
                    # however long the answer took.
                    self._commit_boundary_ms = self._vendor_audio_duration()
                    self._total_audio_bytes = 0
                    self._final_cursor_ms = max(
                        self._final_cursor_ms,
                        self.audio_timeline.get_total_user_audio_duration(),
                    )
        except asyncio.CancelledError:
            if not self.stopped:
                raise
        except Exception as caught:
            error = self._router_error(caught)
        finally:
            if error is not None:
                await self._reset_connection(error, epoch)
            if not self.stopped:
                # Reports read mutable base metadata and session_id. Attribute
                # them to the finalize only while reporting, after commit
                # releases its I/O lock.
                async with self._metadata_lock:
                    previous = self.metadata, self.session_id
                    context = self._finalize_context
                    if context is not None:
                        self.metadata = context
                        self.session_id = context.get(
                            "session_id", self.session_id
                        )
                    try:
                        if ended:
                            self.last_finalize_time = None
                        if acknowledged and self.last_finalize_time is not None:
                            # No non-empty final consumed the finalize: the
                            # provider had already finalized the turn, or the
                            # Router answered with an empty final. TTLW is the
                            # latency to that answer.
                            elapsed = (
                                asyncio.get_running_loop().time()
                                - self.last_finalize_time
                            )
                            await self._send_metrics_ttlw(int(elapsed * 1000))
                            self.last_finalize_time = None
                        await self.send_asr_finalize_end()
                    finally:
                        self.metadata, self.session_id = previous
                        if self.uuid == turn_id and not ended:
                            # No final ended the turn (timeout, empty answer,
                            # disconnect or error). The next turn takes a new
                            # result id; a late final keeps this one.
                            self.uuid = self._get_uuid()

    def _finalizes_ended_session(self) -> bool:
        """A finalize of a TEN session whose stream has ended."""
        if not self.config or not self.config.continuation:
            return False
        context = self._finalize_context or {}
        return str(context.get("session_id")) in self._ended_sessions

    async def _commit_stream(self, client: SpekoASRClient) -> bool:
        """Commit a continuing stream's audio: True once answered. A commit
        that times out or that the stream could not answer is over: the
        finalize ends, and a late answer is a plain final of the next turn."""
        self._commit_task = asyncio.create_task(client.commit())
        try:
            await self._commit_task
            return True
        except SpekoCommitTimeout as timeout:
            self.ten_env.log_warn(
                "Speko ASR commit was not acknowledged: "
                f"{_safe_field(timeout.code)}",
                category=LOG_CATEGORY_VENDOR,
            )
            return False
        finally:
            self._commit_task = None

    async def _reset_connection(
        self,
        error: SpekoRouterError,
        epoch: int | None = None,
        *,
        setup: bool = False,
    ) -> None:
        if self.stopped or (
            epoch is not None and epoch != self._connection_epoch
        ):
            return
        # Invalidate before the first await. Error + close callbacks for the
        # same generation now have exactly one owner and one error report.
        self._detach_client()
        # One classification drives the latch and every report.
        code = self._module_error_code(error, setup=setup)
        fatal = code == ModuleErrorCode.FATAL_ERROR
        if getattr(error, "refused", False) is True:
            # The Router refused to continue: an answer, not an outage. The
            # fresh session gets its own attempts.
            self._reconnect_attempts = 0
        if fatal:
            self._permanent_error = error
        await self._report_router_error(error, code)
        await self.on_disconnected(
            code=code.value,
            message=safe_error(error),
            vendor_info=self._vendor_info(error),
        )
        if fatal and setup:
            # start_connection releases the failed handshake itself.
            return
        self._schedule_reconnect()

    async def _on_router_disconnect(
        self, error: SpekoRouterError | None
    ) -> None:
        if error is not None:
            await self._reset_connection(error, self._connection_epoch)
            return
        # A completed close handshake (1000/1001, or session.closed) is not a
        # failure: report the disconnect and recover without an asr_error.
        if self.stopped:
            return
        self._detach_client()
        await self.on_disconnected(message="Speko ASR session closed")
        self._schedule_reconnect()

    async def _on_router_event(self, event: dict[str, Any]) -> None:
        epoch = self._connection_epoch
        event_type = event.get("type")
        if event_type == "session.ready":
            self._route = _safe_route(event.get("route"))
            self._reconnect_attempts = 0
            self.ten_env.log_info(
                "Speko ASR session.ready: "
                f"request_id={_safe_field(event.get('request_id'))} "
                f"route={self._route.get('provider', '')}/"
                f"{self._route.get('model', '')} "
                f"region={self._route.get('region', '')} "
                f"attempt_id={self._route.get('attempt_id', '')}",
                category=LOG_CATEGORY_KEY_POINT,
            )
            # Requeue in order through the base consumer, which reads metadata
            # per frame. No new ingress is needed to release buffered audio.
            if not self.buffered_frames.empty():
                replay = []
                while not self.buffered_frames.empty():
                    replay.append(self.buffered_frames.get_nowait())
                session = self._buffered_session
                # Frames still queued reach the consumer only once it is
                # connected, past its session check. Hold them to the same
                # boundary: one stream must not carry two sessions' audio.
                while not self.audio_frames_queue.empty():
                    frame = self.audio_frames_queue.get_nowait()
                    frame_session = self._frame_session_id(frame)
                    if frame_session is None:
                        frame_session = session
                    if replay and frame_session != session:
                        self._record_dropped_frames(replay)
                        replay = []
                    session = frame_session
                    replay.append(frame)
                self.buffered_frames_size = 0
                self._buffered_session = None
                self._audio_queue_drained.clear()
                for frame in replay:
                    self.audio_frames_queue.put_nowait(frame)
            await self.on_connected()
            if self.stopped or epoch != self._connection_epoch:
                return
            await self.send_connect_delay_metrics(
                int((time.monotonic() - self._connect_started_at) * 1000)
            )
        elif event_type in {"transcript.delta", "transcript.final"}:
            client = self.client
            if client is not None and _continuing(client):
                await self._send_stream_result(
                    client, event, final=event_type == "transcript.final"
                )
            else:
                await self._send_transcript(
                    event, final=event_type == "transcript.final"
                )
        elif event_type == "session.reconnecting":
            # The stream continues in a new session; input keeps going to
            # its replay log, so TEN sees no disconnect.
            cause = _safe_field(event.get("cause")) or "socket_closed"
            self.ten_env.log_warn(
                "Speko ASR stream dropped, continuing in a new session: "
                f"cause={cause}",
                category=LOG_CATEGORY_KEY_POINT,
            )
            if event.get("clean") is not True:
                # A failure, not a completed close handshake: TEN's rules
                # want a non-fatal error even though the stream recovers.
                await self._report_router_error(
                    SpekoRouterError(
                        cause,
                        "Speko ASR stream dropped; continuing in a new session",
                        retryable=True,
                    ),
                    ModuleErrorCode.NON_FATAL_ERROR,
                )
        elif event_type in {"session.continued", "session.restarted"}:
            self._route = _safe_route(event.get("route"))
            self._reconnect_attempts = 0
            self.ten_env.log_info(
                f"Speko ASR {event_type}: "
                f"request_id={_safe_field(event.get('request_id'))} "
                f"route={self._route.get('provider', '')}/"
                f"{self._route.get('model', '')} "
                f"replayed_ms={_safe_field(event.get('replayed_ms'))} "
                f"exact={event.get('exact') is True}",
                category=LOG_CATEGORY_KEY_POINT,
            )
        elif event_type == "session.gap":
            await self._report_gap(event)
        elif event_type in {"usage.updated", "session.closed"}:
            await self.send_vendor_metrics(
                {"usage": dict(event.get("usage", {}))}
            )

    async def _send_transcript(
        self, event: dict[str, Any], *, final: bool
    ) -> None:
        epoch = self._connection_epoch
        text = str(event.get("text", ""))
        if not text.strip():
            return
        segments = []
        for segment in event.get("segments") or []:
            try:
                start, end = int(segment["start_ms"]), int(segment["end_ms"])
                if 0 <= start <= end:
                    segments.append((start, end, str(segment.get("text", ""))))
            except (KeyError, TypeError, ValueError):
                continue
        # Answers a commit whose finalize already ended: it belongs to that
        # turn and leaves the current turn's clock, cursor and finalize alone.
        late = event.get(LATE_COMMIT_CONTEXT)
        if not isinstance(late, dict):
            late = None
        words: list[ASRWord] = []
        if segments:
            if late is None:
                first = min(start for start, _, _ in segments)
                # Most providers keep a stream clock, which places audio sent
                # after a commit at or past its boundary. The first segment
                # after a commit that would fall before it comes from a clock
                # restarted at the commit, whatever the earlier finals held.
                if (
                    self._commit_boundary_ms is not None
                    and self._provider_origin_ms + first
                    < self._commit_boundary_ms
                ):
                    self._provider_origin_ms = self._commit_boundary_ms
                self._commit_boundary_ms = None
                origin = self._provider_origin_ms
            else:
                origin = late["provider_origin_ms"]
            for start, end, word in segments:
                mapped_start = (
                    self.audio_timeline.get_audio_duration_before_time(
                        origin + start
                    )
                )
                mapped_end = self.audio_timeline.get_audio_duration_before_time(
                    origin + end
                )
                words.append(
                    ASRWord(
                        word=word,
                        start_ms=mapped_start,
                        duration_ms=max(0, mapped_end - mapped_start),
                        stable=final,
                    )
                )
            start_ms = min(word.start_ms for word in words)
            end_ms = max(word.start_ms + word.duration_ms for word in words)
        elif late is not None:
            start_ms, end_ms = late["start_ms"], late["end_ms"]
        else:
            start_ms = self._final_cursor_ms
            end_ms = self.audio_timeline.get_total_user_audio_duration()
        async with self._metadata_lock:
            if self.stopped or epoch != self._connection_epoch:
                return
            previous = self.metadata, self.session_id
            turn = self.uuid, self.last_finalize_time
            if late is not None:
                # Report under that turn's session and result id. The active
                # finalize's TTLW belongs to the current turn's own final.
                self.session_id = late.get("session_id")
                self.uuid = late["result_id"]
                self.last_finalize_time = None
                metadata = copy.deepcopy(late.get("metadata") or {})
            else:
                metadata = copy.deepcopy(self.metadata or {})
            info = metadata.setdefault("asr_info", {})
            if not isinstance(info, dict):
                info = metadata["asr_info"] = {}
            info.update(vendor=self.vendor(), locked=False)
            if event.get("speaker") is not None:
                info["speaker"] = event["speaker"]
            self.metadata = metadata
            try:
                await self.send_asr_result(
                    ASRResult(
                        text=text,
                        final=final,
                        start_ms=start_ms,
                        duration_ms=max(0, end_ms - start_ms),
                        language=(
                            self.config.language if self.config else "en-US"
                        ),
                        words=words,
                        metadata=copy.deepcopy(metadata),
                    )
                )
            finally:
                self.metadata, self.session_id = previous
                if late is not None:
                    self.uuid, self.last_finalize_time = turn
        if final and late is None:
            self._final_cursor_ms = max(self._final_cursor_ms, end_ms)

    async def _send_stream_result(
        self, client: SpekoASRClient, event: dict[str, Any], *, final: bool
    ) -> None:
        """A continuing stream's result on TEN's timeline. Its times are on
        the stream's one timeline, which starts at client.origin_ms; timed
        words keep their places, an untimed result runs from where the last
        final ended to its covered_ms, or to the stream's audio so far."""
        epoch = self._connection_epoch
        assert _continuing(client)
        ledger = client.stream.ledger
        self._sync_stream(client)
        if event.get("commit_failed"):
            self.ten_env.log_warn(
                "Speko ASR commit was not answered: "
                f"{_safe_field(event.get('commit_failed'))}",
                category=LOG_CATEGORY_VENDOR,
            )
        origin = client.origin_ms
        covered = event.get("covered_ms")
        covered = covered if type(covered) is int and covered >= 0 else None
        words: list[ASRWord] = []
        for segment in event.get("segments") or []:
            try:
                start, end = int(segment["start_ms"]), int(segment["end_ms"])
            except (KeyError, TypeError, ValueError):
                continue
            if 0 <= start <= end:
                mapped = self._real_ms(origin + start, start=True)
                words.append(
                    ASRWord(
                        word=str(segment.get("text", "")),
                        start_ms=mapped,
                        duration_ms=max(
                            0, self._real_ms(origin + end) - mapped
                        ),
                        stable=final,
                    )
                )
        if words:
            start_ms = min(word.start_ms for word in words)
            end_ms = max(word.start_ms + word.duration_ms for word in words)
        else:
            start_ms = self._final_cursor_ms
            stream_end = (
                covered if covered is not None else ledger.ms(ledger.accepted)
            )
            end_ms = max(start_ms, self._real_ms(origin + stream_end))
        text = str(event.get("text", ""))
        if text.strip():
            async with self._metadata_lock:
                if self.stopped or epoch != self._connection_epoch:
                    return
                metadata = copy.deepcopy(self.metadata or {})
                info = metadata.setdefault("asr_info", {})
                if not isinstance(info, dict):
                    info = metadata["asr_info"] = {}
                info.update(vendor=self.vendor(), locked=False)
                if event.get("speaker") is not None:
                    info["speaker"] = event["speaker"]
                previous, self.metadata = self.metadata, metadata
                try:
                    await self.send_asr_result(
                        ASRResult(
                            text=text,
                            final=final,
                            start_ms=start_ms,
                            duration_ms=max(0, end_ms - start_ms),
                            language=(
                                self.config.language if self.config else "en-US"
                            ),
                            words=words,
                            metadata=copy.deepcopy(metadata),
                        )
                    )
                finally:
                    self.metadata = previous
        elif not final or (covered is None and not words):
            # An empty final says where its audio ends only with covered_ms.
            return
        if final:
            self._final_cursor_ms = max(self._final_cursor_ms, end_ms)

    async def _report_gap(self, event: dict[str, Any]) -> None:
        """The transcript of a span of audio is unreliable after a seam:
        words in it may be missing or repeated. A non-fatal error says so;
        the stream itself goes on."""
        client = self.client
        try:
            from_ms, to_ms = int(event["from_ms"]), int(event["to_ms"])
        except (KeyError, TypeError, ValueError):
            return
        if client is None or not _continuing(client):
            return
        self._sync_stream(client)
        await self._send_gap(
            self._real_ms(client.origin_ms + from_ms, start=True),
            self._real_ms(client.origin_ms + to_ms),
            from_ms,
            to_ms,
        )

    async def _send_gap(
        self,
        start: int,
        end: int,
        from_ms: int,
        to_ms: int,
        *,
        ended: bool = False,
    ) -> None:
        """One non-fatal session_gap. ended: the stream ended before the
        words of that audio were final, so they are missing; otherwise a
        seam could not be proved, so words in it may be missing or
        repeated."""
        end = max(start, end)
        if ended:
            message = (
                f"Speko ASR transcript misses the words in {start}-{end} ms "
                "of user audio: its stream ended before they were final"
            )
        else:
            message = (
                "Speko ASR transcript may miss or repeat words in "
                f"{start}-{end} ms of user audio after a reconnect"
            )
        self.ten_env.log_warn(message, category=LOG_CATEGORY_VENDOR)
        await self.send_asr_error(
            ModuleError(
                module="asr",
                code=ModuleErrorCode.NON_FATAL_ERROR.value,
                message=message,
                vendor_info=ModuleErrorVendorInfo(
                    vendor=self.vendor(),
                    code="session_gap",
                    message=f"from_ms={from_ms} to_ms={to_ms}",
                ),
            )
        )

    def _real_ms(self, provider_ms: int, *, start: bool = False) -> int:
        """Where provider_ms (sent audio plus silence) lies on TEN's audio
        timeline (user plus dropped audio). Past what the timeline holds, the
        stream's audio not yet counted as sent follows its end. A start at a
        boundary maps after dropped audio there, an end before it."""
        timeline = self.audio_timeline
        provider_ms = max(0, provider_ms)
        total = (
            timeline.total_user_audio_duration
            + timeline.total_silence_audio_duration
        )
        if provider_ms >= total:
            return (
                timeline.get_total_user_audio_duration() + provider_ms - total
            )
        mapped = timeline.get_audio_duration_before_time(provider_ms)
        if start:
            mapped = max(
                mapped,
                timeline.get_audio_duration_before_time(provider_ms + 1) - 1,
            )
        return mapped

    async def _report_router_error(
        self, error: SpekoRouterError, code: ModuleErrorCode
    ) -> None:
        self.ten_env.log_error(
            f"vendor_error: code={_safe_field(error.code)}, "
            f"message={safe_error(error)}",
            category=LOG_CATEGORY_VENDOR,
        )
        await self.send_asr_error(
            ModuleError(
                module="asr",
                code=code.value,
                message=safe_error(error),
                vendor_info=self._vendor_info(error),
            )
        )

    def _result_context(self) -> dict[str, Any]:
        """Attribution for results answering the commit about to be sent."""
        return {
            "metadata": copy.deepcopy(self.metadata),
            "session_id": self.session_id,
            "result_id": self.uuid,
            "start_ms": self._final_cursor_ms,
            "end_ms": self.audio_timeline.get_total_user_audio_duration(),
            "provider_origin_ms": self._provider_origin_ms,
        }

    def _configure_frame(self) -> dict[str, Any]:
        assert self.config is not None
        frame: dict[str, Any] = {
            "type": "session.configure",
            "audio": {
                "encoding": "pcm_s16le",
                "sample_rate_hz": self.config.sample_rate,
                "channels": self.config.channels,
            },
        }
        if self.config.routing:
            frame["routing"] = self.config.routing
        if self.config.language:
            frame["language"] = self.config.language
        if self.config.options:
            frame["options"] = self.config.options
        return frame

    async def _start_dumper(self) -> None:
        if (
            self.config is None
            or not self.config.dump
            or self.audio_dumper is not None
        ):
            return
        dump_path = Path(self.config.dump_path)
        if dump_path.suffix != ".pcm":
            dump_path = dump_path / "speko_asr_in.pcm"
        dump_path.parent.mkdir(parents=True, exist_ok=True)
        self.audio_dumper = Dumper(str(dump_path))
        await self.audio_dumper.start()

    def _audio_duration_ms(self, byte_count: int) -> int:
        return (
            byte_count
            * 1000
            // (
                self.input_audio_sample_rate()
                * self.input_audio_channels()
                * self.input_audio_sample_width()
            )
        )

    def _vendor_audio_duration(self) -> int:
        return (
            self.audio_timeline.total_user_audio_duration
            + self.audio_timeline.total_silence_audio_duration
        )

    @staticmethod
    def _module_error_code(
        error: SpekoRouterError, *, setup: bool = False
    ) -> ModuleErrorCode:
        if isinstance(error, SpekoContinuationError):
            # A refused continuation says nothing of a fresh session, whose
            # own handshake is classified when it is tried.
            return ModuleErrorCode.NON_FATAL_ERROR
        # A handshake/configuration rejection the Router marks non-retryable
        # would fail the same way on every reconnect.
        if error.code in FATAL_ROUTER_CODES or (setup and not error.retryable):
            return ModuleErrorCode.FATAL_ERROR
        return ModuleErrorCode.NON_FATAL_ERROR

    @staticmethod
    def _router_error(error: Exception) -> SpekoRouterError:
        if isinstance(error, SpekoRouterError):
            return error
        return SpekoRouterError(
            "relay_error", safe_error(error), retryable=True
        )

    def _vendor_info(self, error: SpekoRouterError) -> ModuleErrorVendorInfo:
        return ModuleErrorVendorInfo(
            vendor=self.vendor(),
            code=_safe_field(error.code),
            message=safe_error(error),
        )
