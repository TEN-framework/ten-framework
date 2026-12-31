#
# This file is part of TEN Framework, an open source project.
# Licensed under the Apache License, Version 2.0.
# See the LICENSE file for more information.
#
"""Blaze realtime speech-to-text over one long-lived WebSocket.

Blaze closes utterances on its own (turn detection) and on request
(`input_audio.commit`); either way it sends `transcript.text.done`. A
finalize therefore commits, and the next done event - empty or not - is the
acknowledgement that ends it.
"""

from __future__ import annotations

import asyncio
import copy
import json
import os
import time
from collections import deque
from collections.abc import Coroutine
from dataclasses import dataclass
from typing import Any

from typing_extensions import override

from ten_ai_base.asr import (
    ASRBufferConfig,
    ASRBufferConfigModeKeep,
    ASRResult,
    AsyncASRBaseExtension,
)
from ten_ai_base.const import LOG_CATEGORY_KEY_POINT, LOG_CATEGORY_VENDOR
from ten_ai_base.dumper import Dumper
from ten_ai_base.message import (
    ModuleError,
    ModuleErrorCode,
    ModuleErrorVendorInfo,
    ModuleType,
)
from ten_runtime import AsyncTenEnv, AudioFrame, Data

from .config import SAMPLE_RATE, BlazeSTTConfig, Session
from .connection import BlazeSTTConnection, ConnectRejectedError

VENDOR = "blaze"
DUMP_FILE_NAME = "blaze_stt_in.pcm"
BYTES_PER_MS = SAMPLE_RATE * 2 // 1000
# Audio kept while disconnected: 10 s of 16 kHz mono PCM16.
AUDIO_BUFFER_BYTE_LIMIT = 10 * 1000 * BYTES_PER_MS
RECONNECT_MAX_DELAY_S = 8.0
# Blaze error types that no retry can fix.
FATAL_ERROR_TYPES = frozenset(
    {
        "authentication_error",
        "permission_error",
        "insufficient_credits_error",
    }
)
FATAL_HTTP_STATUSES = frozenset({400, 401, 402, 403, 404})


@dataclass
class _Finalize:
    """One asr_finalize, completed exactly once."""

    finalize_id: str | None
    metadata: dict[str, Any]
    # Frames received before this finalize; commit after they are sent.
    # None until the audio kept while connecting has been sent.
    target: int | None = 0
    committed: bool = False
    done: bool = False
    timer: asyncio.Task[None] | None = None


class BlazeSTTExtension(AsyncASRBaseExtension):
    def __init__(self, name: str) -> None:
        super().__init__(name)
        self.config: BlazeSTTConfig | None = None
        self.session: Session | None = None
        self._init_error: str | None = None
        self._fatal = False
        self._stopping = False
        self._connecting = False
        self._connection: BlazeSTTConnection | None = None
        # The one connection whose callbacks are acted on.
        self._live: BlazeSTTConnection | None = None
        self._ready = False
        self._connect_started = 0.0
        self._attempts = 0
        self._reconnect_task: asyncio.Task[None] | None = None
        self._dumper: Dumper | None = None
        # Audio time (ms) handed to Blaze before the current connection.
        self._origin_ms = 0
        # Audio time (ms) handed to Blaze on the current connection.
        self._sent_ms = 0
        # Stream time (ms) where the last finished utterance ended.
        self._last_end_ms = 0
        self._generation = 0
        self._frames_in = 0
        self._frames_sent = 0
        self._stamps: dict[int, tuple[int, int]] = {}
        self._pending: deque[_Finalize] = deque()
        self._finalize_metadata: dict[str, Any] | None = None
        self._closing_task: asyncio.Task[None] | None = None

    # ---------- configuration ----------

    @override
    async def on_init(self, ten_env: AsyncTenEnv) -> None:
        await super().on_init(ten_env)
        config_json, _ = await ten_env.get_property_to_json("")
        try:
            self.config = BlazeSTTConfig.model_validate_json(
                config_json or "{}"
            )
            self.session = self.config.build()
        except Exception as e:  # pylint: disable=broad-exception-caught
            self._init_error = self._clean(str(e))
            ten_env.log_error(
                f"invalid Blaze config: {self._init_error}",
                category=LOG_CATEGORY_KEY_POINT,
            )
            await self._report(
                self._init_error, fatal=True, code="invalid_config"
            )
            return
        ten_env.log_info(
            f"config: dump={self.config.dump}, "
            f"finalize_timeout_ms={self.config.finalize_timeout_ms}, "
            f"reconnect_max_attempts={self.config.reconnect_max_attempts}, "
            f"url={self.session.url}, {self.session.summary()}",
            category=LOG_CATEGORY_KEY_POINT,
        )
        for warning in self.session.warnings:
            ten_env.log_warn(warning, category=LOG_CATEGORY_KEY_POINT)
        if self.config.dump:
            self._dumper = Dumper(
                os.path.join(self.config.dump_path, DUMP_FILE_NAME)
            )
            await self._dumper.start()

    @override
    async def on_deinit(self, ten_env: AsyncTenEnv) -> None:
        await super().on_deinit(ten_env)
        if self._dumper is not None:
            await self._dumper.stop()
            self._dumper = None

    @override
    def vendor(self) -> str:
        return VENDOR

    @override
    def vendor_metadata(self) -> dict[str, Any]:
        if self.session is None:
            return {}
        return {
            "model": self.session.model,
            "language": self.session.language,
            "url": self.session.url,
        }

    @override
    def input_audio_sample_rate(self) -> int:
        return SAMPLE_RATE

    @override
    def buffer_strategy(self) -> ASRBufferConfig:
        return ASRBufferConfigModeKeep(byte_limit=AUDIO_BUFFER_BYTE_LIMIT)

    @override
    def is_connected(self) -> bool:
        return (
            self._ready
            and self._connection is not None
            and self._connection.is_open()
        )

    def _clean(self, text: str) -> str:
        """Remove the API key from a message."""
        key = self.config.api_key() if self.config is not None else ""
        if len(key) >= 4:
            text = text.replace(key, "***")
        return text

    async def _report(
        self,
        message: str,
        *,
        fatal: bool,
        code: str,
        vendor_message: str | None = None,
    ) -> None:
        await self.send_asr_error(
            ModuleError(
                module=ModuleType.ASR,
                code=(
                    ModuleErrorCode.FATAL_ERROR.value
                    if fatal
                    else ModuleErrorCode.NON_FATAL_ERROR.value
                ),
                message=message,
            ),
            ModuleErrorVendorInfo(
                vendor=VENDOR,
                code=code,
                message=(
                    vendor_message if vendor_message is not None else message
                ),
            ),
        )

    def _spawn(
        self, coroutine: Coroutine[Any, Any, None]
    ) -> asyncio.Task[None]:
        """A background task whose failure is logged, never left unread."""
        task = asyncio.create_task(coroutine)
        task.add_done_callback(self._task_done)
        return task

    def _task_done(self, task: asyncio.Task[None]) -> None:
        if task.cancelled():
            return
        error = task.exception()
        if error is not None:
            self.ten_env.log_error(
                f"background task failed: {type(error).__name__}: "
                f"{self._clean(str(error))}"
            )

    # ---------- connection ----------

    def _refusal(self) -> str | None:
        """Why no connection may be opened now, if any."""
        if self._stopping:
            return "stopped"
        if self._init_error is not None or self._fatal:
            return "fatal error"
        return None

    @override
    async def start_connection(self) -> None:
        refusal = self._refusal()
        if refusal is not None:
            await self.on_disconnected(message=refusal)
            return
        if self._live is not None or self._connecting:
            return
        assert self.session is not None
        self._connecting = True
        connection = BlazeSTTConnection(
            self.session,
            lambda message: self._on_message(connection, message),
            lambda code, reason, clean: self._on_closed(
                connection, code, reason, clean
            ),
        )
        self._live = connection
        self._ready = False
        self._connect_started = time.monotonic()
        try:
            await connection.open()
        except Exception as e:  # pylint: disable=broad-exception-caught
            self._live = None
            await self._on_connect_failed(e)
            return
        finally:
            self._connecting = False
        self._connection = connection

    async def _on_connect_failed(self, e: Exception) -> None:
        if isinstance(e, ConnectRejectedError):
            status: int | None = e.status
            message = self._clean(e.message or f"HTTP {e.status}")
        else:
            status = None
            message = self._clean(f"{type(e).__name__}: {e}")
        fatal = status in FATAL_HTTP_STATUSES
        if fatal:
            self._fatal = True
        self.ten_env.log_error(
            f"vendor_error: connect failed: {status} {message}",
            category=LOG_CATEGORY_VENDOR,
        )
        await self._report(
            message,
            fatal=fatal,
            code=str(status) if status else "connect_failed",
        )
        await self.on_disconnected(code=status or 0, message=message)
        if not fatal:
            self._schedule_reconnect()

    async def _on_ready(self, connection: BlazeSTTConnection) -> None:
        """session.created: Blaze takes audio from here on."""
        self._attempts = 0
        self._generation += 1
        self._frames_in = self._frames_sent = 0
        self._stamps.clear()
        self._origin_ms += self._sent_ms
        self._sent_ms = 0
        self._last_end_ms = 0
        delay_ms = int((time.monotonic() - self._connect_started) * 1000)
        # Audio kept during the outage goes out before any live frame: the
        # base keeps buffering live frames until _ready is set below.
        await self._drain_buffer(connection)
        if connection is not self._live or not connection.is_open():
            return  # its close is reported by _on_closed
        self._ready = True
        # A finalize that arrived before session.created or during the drain
        # follows every kept frame, all sent by now; live frames count on
        # from here.
        for entry in self._pending:
            if entry.target is None:
                entry.target = self._frames_in
        await self._commit_due(connection)
        self.ten_env.log_info(
            "vendor_status_changed: session.created",
            category=LOG_CATEGORY_VENDOR,
        )
        await self.on_connected()
        await self.send_connect_delay_metrics(delay_ms)

    async def _drain_buffer(self, connection: BlazeSTTConnection) -> None:
        while not self._stopping:
            try:
                frame = self.buffered_frames.get_nowait()
            except asyncio.QueueEmpty:
                self.buffered_frames_size = 0
                return
            data = bytes(frame.get_buf())
            self.buffered_frames_size -= len(data)
            self._take_metadata(frame)
            if not await self._push(connection, data):
                return

    def _take_metadata(self, frame: AudioFrame) -> None:
        """Adopt a kept frame's metadata, as the base does for live frames,
        so results carry the session_id of audio sent before connecting."""
        raw, err = frame.get_property_to_json("metadata")
        if err or not raw:
            return
        try:
            metadata = json.loads(raw)
        except ValueError:
            return
        if isinstance(metadata, dict):
            self.metadata = metadata
            self.session_id = metadata.get("session_id", self.session_id)

    async def _on_closed(
        self,
        connection: BlazeSTTConnection,
        code: int | None,
        reason: str,
        clean: bool,
    ) -> None:
        if connection is not self._live:
            return  # a connection already replaced
        self._live = None
        self._connection = None
        self._ready = False
        self._generation += 1
        await self._complete_all()
        if self._stopping:
            await self.on_disconnected(message="stopped")
            return
        message = self._clean(reason or "closed")
        self.ten_env.log_warn(
            f"vendor_status_changed: closed {code} {message}",
            category=LOG_CATEGORY_VENDOR,
        )
        # Blaze closes 1008 after an authentication failure.
        if code == 1008 and not self._fatal:
            self._fatal = True
            await self._report(message, fatal=True, code=str(code))
        elif not clean and not self._fatal:
            await self._report(message, fatal=False, code=str(code or 1006))
        await self.on_disconnected(code=code or 0, message=message)
        if not self._fatal:
            self._schedule_reconnect()

    def _schedule_reconnect(self) -> None:
        if self._reconnect_task is not None and not self._reconnect_task.done():
            return
        self._reconnect_task = self._spawn(self._reconnect())

    async def _reconnect(self) -> None:
        assert self.config is not None
        limit = self.config.reconnect_max_attempts
        base_s = max(0, self.config.reconnect_delay_ms) / 1000
        while self._refusal() is None and self._live is None:
            if 0 < limit <= self._attempts:
                self._fatal = True
                await self._report(
                    f"gave up after {self._attempts} reconnect attempts",
                    fatal=True,
                    code="reconnect_exhausted",
                )
                return
            self._attempts += 1
            # Bounded exponent: a long outage must not overflow the float.
            delay = min(
                base_s * 2 ** min(self._attempts - 1, 16),
                RECONNECT_MAX_DELAY_S,
            )
            await asyncio.sleep(delay)
            if self._refusal() is None:
                await self.start_connection()

    @override
    async def stop_connection(self) -> None:
        self._stopping = True
        task, self._reconnect_task = self._reconnect_task, None
        if task is not None and task is not asyncio.current_task():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        await self._complete_all()
        connection = self._live
        if connection is not None:
            await connection.close()
        self._live = None
        self._connection = None
        self._ready = False

    # ---------- audio ----------

    @override
    async def on_audio_frame(
        self, ten_env: AsyncTenEnv, audio_frame: AudioFrame
    ) -> None:
        # Stamp before the base queues the frame so a finalize commits right
        # after the last frame received before it.
        if self.is_connected() and audio_frame.get_buf():
            self._frames_in += 1
            self._stamps[id(audio_frame)] = (self._generation, self._frames_in)
        await super().on_audio_frame(ten_env, audio_frame)

    async def _push(self, connection: BlazeSTTConnection, data: bytes) -> bool:
        if len(data) % 2:
            data += b"\x00"
        if not await connection.send_audio(data):
            return False
        if self._dumper is not None:
            await self._dumper.push_bytes(data)
        ms = len(data) // BYTES_PER_MS
        self._sent_ms += ms
        self.audio_timeline.add_user_audio(ms)
        return True

    @override
    async def send_audio(
        self, frame: AudioFrame, session_id: str | None
    ) -> bool:
        connection = self._connection
        if connection is None or not self.is_connected():
            self._stamps.pop(id(frame), None)
            return False
        stamp = self._stamps.pop(id(frame), None)
        if not await self._push(connection, bytes(frame.get_buf())):
            return False
        if stamp is not None and stamp[0] == self._generation:
            self._frames_sent = stamp[1]
            await self._commit_due(connection)
        return True

    # ---------- finalize ----------

    @override
    async def on_data(self, ten_env: AsyncTenEnv, data: Data) -> None:
        if data.get_name() == "asr_finalize":
            raw, err = data.get_property_to_json("metadata")
            try:
                metadata = None if err else json.loads(raw or "null")
            except ValueError:
                metadata = None
            if isinstance(metadata, dict):
                self._finalize_metadata = metadata
        try:
            await super().on_data(ten_env, data)
        finally:
            self._finalize_metadata = None

    @override
    async def finalize(self, session_id: str | None) -> None:
        metadata = copy.deepcopy(self._finalize_metadata or self.metadata or {})
        if session_id is not None:
            metadata.setdefault("session_id", session_id)
        entry = _Finalize(
            self.finalize_id,
            metadata,
            target=self._frames_in if self._ready else None,
        )
        connection = self._connection
        if self._refusal() is not None or connection is None:
            # Nothing will answer it: end it now rather than make the
            # caller wait for a timeout.
            await self._complete(entry)
            return
        self._pending.append(entry)
        entry.timer = self._spawn(self._deadline(entry))
        await self._commit_due(connection)

    async def _commit_due(self, connection: BlazeSTTConnection) -> None:
        """Commit every finalize whose earlier audio has been sent."""
        # A failed commit completes its entry, which removes it from
        # _pending: walk a copy so that never breaks the loop.
        for entry in list(self._pending):
            if (
                entry.done
                or entry.committed
                or entry.target is None
                or entry.target > self._frames_sent
            ):
                continue
            entry.committed = True
            if not await connection.commit():
                await self._complete(entry)

    async def _deadline(self, entry: _Finalize) -> None:
        assert self.config is not None
        await asyncio.sleep(self.config.finalize_timeout_ms / 1000)
        self.ten_env.log_warn(
            f"asr_finalize {entry.finalize_id}: no transcript.text.done, "
            "timed out",
            category=LOG_CATEGORY_KEY_POINT,
        )
        await self._complete(entry)

    async def _complete(self, entry: _Finalize) -> None:
        if entry.done:
            return
        entry.done = True
        if entry in self._pending:
            self._pending.remove(entry)
        if (
            entry.timer is not None
            and entry.timer is not asyncio.current_task()
        ):
            entry.timer.cancel()
        self.finalize_id = entry.finalize_id
        latest, self.metadata = self.metadata, entry.metadata
        try:
            await self.send_asr_finalize_end()
        finally:
            # Unless a frame replaced it meanwhile.
            if self.metadata is entry.metadata:
                self.metadata = latest

    async def _complete_all(self) -> None:
        for entry in list(self._pending):
            await self._complete(entry)

    # ---------- results ----------

    async def _on_message(
        self, connection: BlazeSTTConnection, message: dict[str, Any]
    ) -> None:
        if connection is not self._live:
            return
        kind = message.get("type")
        try:
            if kind == "session.created":
                await self._on_ready(connection)
            elif kind == "transcript.text.partial":
                await self._on_partial(message)
            elif kind == "transcript.text.done":
                await self._on_done(message)
            elif kind == "error":
                await self._on_vendor_error(connection, message)
            else:
                self.ten_env.log_debug(
                    f"vendor_message: type={kind}",
                    category=LOG_CATEGORY_VENDOR,
                )
        except Exception as e:  # pylint: disable=broad-exception-caught
            self.ten_env.log_error(
                f"vendor_message {kind} not handled: {type(e).__name__}: {e}",
            )

    def _real_ms(self, vendor_ms: int) -> int:
        """Blaze stream time on this connection -> user audio timeline."""
        return int(
            self.audio_timeline.get_audio_duration_before_time(
                self._origin_ms + max(0, vendor_ms)
            )
        )

    def _language(self) -> str:
        return self.session.reported_language if self.session else ""

    def _extend_deadline(self) -> None:
        """Blaze is still transcribing audio sent before the commit: the
        finalize timeout counts from its latest progress."""
        for entry in self._pending:
            if entry.committed and not entry.done:
                if entry.timer is not None:
                    entry.timer.cancel()
                entry.timer = self._spawn(self._deadline(entry))
                return

    async def _on_partial(self, message: dict[str, Any]) -> None:
        text = str(message.get("text") or "").strip()
        if not text:
            return
        self._extend_deadline()
        start = self._last_end_ms
        await self.send_asr_result(
            ASRResult(
                text=text,
                final=False,
                start_ms=self._real_ms(start),
                duration_ms=max(0, self._sent_ms - start),
                language=self._language(),
                words=[],
            )
        )

    async def _on_done(self, message: dict[str, Any]) -> None:
        text = str(message.get("text") or "").strip()
        if text:
            start = _as_ms(message.get("start_ms"), self._last_end_ms)
            end = max(start, _as_ms(message.get("end_ms"), start))
            self._last_end_ms = end
            asr_info: dict[str, Any] = {"vendor": VENDOR}
            if message.get("speaker") is not None:
                asr_info["speaker"] = str(message["speaker"])
            await self.send_asr_result(
                ASRResult(
                    text=text,
                    final=True,
                    start_ms=self._real_ms(start),
                    duration_ms=end - start,
                    language=self._language(),
                    words=[],
                    metadata={"asr_info": asr_info},
                )
            )
        # Every done after a commit, empty or not, acknowledges one.
        for entry in list(self._pending):
            if entry.committed:
                await self._complete(entry)
                break

    async def _on_vendor_error(
        self, connection: BlazeSTTConnection, message: dict[str, Any]
    ) -> None:
        error = message.get("error")
        if not isinstance(error, dict):
            error = {"message": str(message.get("text") or error or "")}
        kind = str(error.get("type") or "")
        code = str(error.get("code") or kind or "error")
        text = self._clean(str(error.get("message") or "Blaze error"))
        # A refused session.update is a bad config: it will fail every time.
        fatal = kind in FATAL_ERROR_TYPES or (
            kind == "invalid_request_error" and not self._ready
        )
        self.ten_env.log_error(
            f"vendor_error: {kind} {code}: {text}",
            category=LOG_CATEGORY_VENDOR,
        )
        if self._fatal:
            return  # already reported once
        if fatal:
            self._fatal = True
        await self._report(
            f"{kind}: {text}" if kind else text,
            fatal=fatal,
            code=code,
            vendor_message=text,
        )
        if fatal:
            # Not awaited: this runs on the connection's own reader.
            self._closing_task = self._spawn(connection.close())


def _as_ms(value: Any, default: int) -> int:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return default
    return max(0, int(value))
