import asyncio
import copy
import json
import os
import re
import time
from collections import deque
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
)
from ten_ai_base.struct import ASRWord
from ten_ai_base.utils import redact_headers
from ten_runtime import AsyncTenEnv, AudioFrame, Data

from .config import Reson8Config, Session, report_language
from .const import (
    AUDIO_BUFFER_BYTE_LIMIT,
    BATCH_BYTES,
    BYTES_PER_MS,
    CLOSE_TIMEOUT_S,
    DEFAULT_RECONNECT_MAX_ATTEMPTS,
    DUMP_FILE_NAME,
    FAST_CLOSE_LIMIT,
    FAST_CLOSE_S,
    FATAL_HTTP_STATUSES,
    MODULE_NAME_ASR,
    RECONNECT_MAX_DELAY_S,
    SAMPLE_RATE,
    VENDOR,
)
from .reconnect_manager import ReconnectBudget
from .recognition import ConnectRejectedError, Reson8Connection

STOP_TIMEOUT_S = 2.0
_URL_QUERY = re.compile(r"([a-zA-Z][a-zA-Z0-9+.-]*://[^\s?]*)\?\S*")
_URL_USER = re.compile(r"://[^\s/@]+@")
# A credential-like name=value pair outside any URL, as a proxy may echo it.
# The name must have a credential word as a whole component (so `max_tokens`
# and `signal` stay readable); the value may be quoted or carry a scheme.
_CREDENTIAL_PAIR = re.compile(
    r"(?i)\b((?:[a-z0-9]+[_.-])*"
    r"(?:api_?key|apikey|key|token|secret|sig|signature|subscription|auth|"
    r"authorization|pass|passwd|password|credential|credentials)"
    r"(?:[_.-][a-z0-9]+)*)(\s*=\s*)"
    r"(?:(?:bearer|basic|apikey|token)\s+)?"
    r"(?:\"[^\"]*\"|'[^']*'|[^\s&,;\"']+)"
)


@dataclass
class _Finalize:
    """One asr_finalize, completed exactly once."""

    seq: str
    finalize_id: str | None
    flushless: bool
    done: bool = False
    timer: asyncio.Task[None] | None = None
    # Index of the last audio frame received before this finalize.
    target: int = 0
    # Echoed in asr_finalize_end: later audio may carry another session.
    metadata: dict[str, Any] | None = None


class Reson8ASRExtension(AsyncASRBaseExtension):
    def __init__(self, name: str):
        super().__init__(name)
        self.config: Reson8Config | None = None
        self.session: Session | None = None
        self._init_error: str | None = None
        self._connection: Reson8Connection | None = None
        # The one connection whose callbacks are acted on, published or not.
        self._live: Reson8Connection | None = None
        self._finalize_metadata: dict[str, Any] | None = None
        self._connecting = False
        self._stopping = False
        self._fatal = False
        self._dumper: Dumper | None = None
        self._budget = ReconnectBudget(
            DEFAULT_RECONNECT_MAX_ATTEMPTS,
            0.5,
            RECONNECT_MAX_DELAY_S,
        )
        self._reconnect_task: asyncio.Task[None] | None = None
        self._connect_started = 0.0
        self._opened_at = 0.0
        self._fast_closes = 0
        # Provider time (ms) already sent before the current connection.
        self._origin_ms = 0
        self._detected_language = ""
        self._batch = bytearray()
        # Ordering barrier for finalize, counted per connection generation.
        self._generation = 0
        self._frames_in = 0
        self._frames_handled = 0
        # id(frame) -> (connection generation, frame index on that connection)
        self._stamps: dict[int, tuple[int, int]] = {}
        # Finalizes waiting for their last frame to be handed to the writer.
        self._cuts: deque[_Finalize] = deque()
        self._pending: deque[_Finalize] = deque()
        self._seq = 0

    # ---------- configuration ----------

    @override
    async def on_init(self, ten_env: AsyncTenEnv) -> None:
        await super().on_init(ten_env)
        config_json, _ = await ten_env.get_property_to_json("")
        try:
            self.config = Reson8Config.model_validate_json(config_json or "{}")
            self.session = self.config.build()
        except Exception as e:
            self._init_error = self._clean(str(e))
            ten_env.log_error(f"invalid Reson8 config: {self._init_error}")
            await self._report(
                self._init_error, fatal=True, code="invalid_config"
            )
            return
        self._budget.base_delay_s = (
            max(0, self.config.reconnect_delay_ms) / 1000
        )
        self._budget.max_attempts = self.config.reconnect_max_attempts
        self._log_config(ten_env, self.config, self.session)
        if self.config.dump:
            self._dumper = Dumper(
                os.path.join(self.config.dump_path, DUMP_FILE_NAME)
            )
            await self._dumper.start()

    def _log_config(
        self,
        ten_env: AsyncTenEnv,
        config: Reson8Config,
        session: Session,
    ) -> None:
        ten_env.log_info(
            f"config: dump={config.dump}, finalize_timeout_ms={config.finalize_timeout_ms}, "
            f"reconnect_max_attempts={config.reconnect_max_attempts}, "
            f"session: {session.summary()}, "
            f"url: {session.safe_url()}, headers: {sorted(redact_headers(session.headers) or {})}",
            category=LOG_CATEGORY_KEY_POINT,
        )
        for warning in session.warnings:
            ten_env.log_warn(warning)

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
            "language": ",".join(self.session.languages) or "auto",
            # Without the query: phrases can be names.
            "url": self.session.safe_url().split("?")[0],
        }

    @override
    def input_audio_sample_rate(self) -> int:
        return SAMPLE_RATE

    @override
    def buffer_strategy(self) -> ASRBufferConfig:
        return ASRBufferConfigModeKeep(byte_limit=AUDIO_BUFFER_BYTE_LIMIT)

    @override
    def is_connected(self) -> bool:
        return self._connection is not None and self._connection.is_open()

    def _clean(self, text: str) -> str:
        """Remove credentials, header values and URL queries from a message."""
        secrets: list[str] = []
        if self.config is not None:
            secrets.append(self.config.api_key())
        if self.session is not None:
            secrets += list(self.session.headers.values())
            secrets += self.session.url_secrets()
        for secret in sorted(secrets, key=len, reverse=True):
            if len(secret) >= 4:
                text = text.replace(secret, "***")
        text = _URL_USER.sub("://***@", _URL_QUERY.sub(r"\1?***", text))
        return _CREDENTIAL_PAIR.sub(r"\1\2***", text)

    async def _report(self, message: str, *, fatal: bool, code: str) -> None:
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
            ModuleErrorVendorInfo(vendor=VENDOR, code=code, message=message),
        )

    # ---------- connection ----------

    def _refusal(self) -> str | None:
        """Why no connection may be opened now, if any."""
        if self._stopping:
            return "stopped"
        if self._init_error is not None or self._fatal:
            self._fatal = True
            return "fatal error"
        return None

    @override
    async def start_connection(self) -> None:
        refusal = self._refusal()
        if refusal is not None:
            await self.on_disconnected(message=refusal)
            return
        if self.is_connected() or self._connecting:
            return
        assert self.config is not None
        assert self.session is not None
        if not self.config.api_key():
            self._fatal = True
            await self._report(
                "Reson8 api_key is required",
                fatal=True,
                code="missing_api_key",
            )
            await self.on_disconnected(message="missing api key")
            return
        self._connecting = True
        try:
            await self._open(self.session)
        finally:
            self._connecting = False

    async def _open(self, session: Session) -> None:
        connection = Reson8Connection(
            session,
            lambda message: self._on_message(connection, message),
            lambda code, reason, clean: self._on_closed(
                connection, code, reason, clean
            ),
        )
        self._live = connection
        self._connect_started = time.monotonic()
        try:
            await connection.open()
        except Exception as e:
            await self._on_connect_failed(e)
            return
        self._opened_at = time.monotonic()
        self._generation += 1
        self._frames_in = self._frames_handled = 0
        self._stamps.clear()
        self._cuts.clear()
        self._origin_ms = (
            self.audio_timeline.total_user_audio_duration
            + self.audio_timeline.total_silence_audio_duration
        )
        await self._drain_buffer(connection)
        if not connection.is_open():
            return  # its close is reported by _on_closed
        if self._stopping:
            await connection.close(CLOSE_TIMEOUT_S)
            await self.on_disconnected(message="stopped")
            return
        self._connection = connection
        self.ten_env.log_info(
            "vendor_status_changed: open",
            category=LOG_CATEGORY_VENDOR,
        )
        await self.on_connected()
        self._budget.refill()
        await self.send_connect_delay_metrics(
            int((self._opened_at - self._connect_started) * 1000),
        )

    async def _on_connect_failed(self, e: Exception) -> None:
        if isinstance(e, ConnectRejectedError):
            status: int | None = e.status
            message = self._clean(e.message)
        else:
            status = None
            message = self._clean(f"{type(e).__name__}: {e}")
        fatal = status in FATAL_HTTP_STATUSES
        if fatal:
            self._fatal = True
        self.ten_env.log_error(
            f"vendor_error: connect failed: {status} {message}"
        )
        await self._report(
            message,
            fatal=fatal,
            code=str(status) if status else "connect_failed",
        )
        await self.on_disconnected(code=status or 0, message=message)
        if not fatal:
            self._schedule_reconnect()

    async def _on_closed(
        self,
        connection: Reson8Connection,
        code: int | None,
        reason: str,
        clean: bool,
    ) -> None:
        if connection is not self._live:
            return  # a connection already replaced
        self._live = None
        self._connection = None
        self._generation += 1
        await self._complete_all()
        if self._stopping:
            await self.on_disconnected(message="stopped")
            return
        lived = time.monotonic() - self._opened_at
        self._fast_closes = self._fast_closes + 1 if lived < FAST_CLOSE_S else 0
        fatal = self._fast_closes >= FAST_CLOSE_LIMIT
        if fatal:
            self._fatal = True
        message = self._clean(reason or "closed")
        if fatal:
            message = f"closed within {FAST_CLOSE_S:g} s of opening {FAST_CLOSE_LIMIT} times: {message}"
        self.ten_env.log_warn(
            f"vendor_status_changed: closed {code} {message}",
            category=LOG_CATEGORY_VENDOR,
        )
        # A completed closing handshake is not an error; it still reconnects.
        if fatal or not clean:
            await self._report(message, fatal=fatal, code=str(code or 1006))
        await self.on_disconnected(code=code or 0, message=message)
        if not fatal:
            self._schedule_reconnect()

    def _schedule_reconnect(self) -> None:
        if self._reconnect_task is not None and not self._reconnect_task.done():
            return
        self._reconnect_task = asyncio.create_task(self._reconnect())

    async def _reconnect(self) -> None:
        while self._refusal() is None and not self.is_connected():
            if not self._budget.can_retry():
                self._fatal = True
                await self._report(
                    f"gave up after {self._budget.attempts} reconnect attempts",
                    fatal=True,
                    code="connect_failed",
                )
                return
            await asyncio.sleep(self._budget.next_delay())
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
        connection = self._connection
        if connection is not None:
            await self._send_batch(connection)
            await connection.close(STOP_TIMEOUT_S)
            self._connection = None
        self._live = None

    # ---------- audio ----------

    @override
    async def on_audio_frame(
        self,
        ten_env: AsyncTenEnv,
        audio_frame: AudioFrame,
    ) -> None:
        # Stamp before the base queues the frame: a finalize is flushed right
        # after the last frame stamped before it, and before any later one.
        if self.is_connected() and audio_frame.get_buf():
            self._frames_in += 1
            self._stamps[id(audio_frame)] = (self._generation, self._frames_in)
        else:
            self._stamps.pop(id(audio_frame), None)
        await super().on_audio_frame(ten_env, audio_frame)

    async def _drain_buffer(self, connection: Reson8Connection) -> None:
        """Send the audio kept during the outage before the connection is published.

        Live frames see no connection until the buffer is empty, so they join
        its end and stay behind it, and a finalize cannot overtake it.
        """
        while not self._stopping:
            try:
                frame = self.buffered_frames.get_nowait()
            except asyncio.QueueEmpty:
                self.buffered_frames_size = 0
                return
            data = bytes(frame.get_buf())
            self.buffered_frames_size -= len(data)
            if not await self._push(connection, data):
                return

    async def _push(self, connection: Reson8Connection, data: bytes) -> bool:
        if self._dumper is not None:
            await self._dumper.push_bytes(data)
        self._batch += data
        if len(self._batch) >= BATCH_BYTES:
            return await self._send_batch(connection)
        return True

    @override
    async def send_audio(
        self, frame: AudioFrame, session_id: str | None
    ) -> bool:
        connection = self._connection
        if connection is None or not connection.is_open():
            return False
        stamp = self._stamps.pop(id(frame), None)
        if not await self._push(connection, bytes(frame.get_buf())):
            return False
        if stamp is not None and stamp[0] == self._generation:
            self._frames_handled = stamp[1]
            while self._cuts and self._cuts[0].target <= self._frames_handled:
                await self._cut(self._cuts.popleft(), connection)
        return True

    async def _send_batch(self, connection: Reson8Connection) -> bool:
        """Send the batched audio, padded to whole samples."""
        data = self._take_batch()
        return not data or await connection.send_audio(data)

    def _take_batch(self) -> bytes:
        """Take the batched audio, padded to whole samples, onto the timeline."""
        if len(self._batch) % 2:
            self._batch.append(0)
        data = bytes(self._batch)
        self._batch.clear()
        self.audio_timeline.add_user_audio(len(data) // BYTES_PER_MS)
        return data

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
        self._seq += 1
        connected = self.is_connected()
        metadata = copy.deepcopy(self._finalize_metadata or self.metadata or {})
        if session_id is not None:
            metadata.setdefault("session_id", session_id)
        entry = _Finalize(
            str(self._seq),
            self.finalize_id,
            flushless=not connected,
            metadata=metadata,
        )
        if self._refusal() is not None:
            # No connection will come to confirm it.
            await self._complete(entry)
            return
        self._pending.append(entry)
        entry.timer = asyncio.create_task(self._deadline(entry))
        connection = self._connection
        if connection is None or not connected:
            return
        entry.target = self._frames_in
        if self._frames_handled >= entry.target:
            await self._cut(entry, connection)
        else:
            self._cuts.append(entry)

    def _timeout_s(self) -> float:
        assert self.config is not None
        return max(0, self.config.finalize_timeout_ms) / 1000

    async def _deadline(self, entry: _Finalize) -> None:
        await asyncio.sleep(self._timeout_s())
        self.ten_env.log_warn(
            f"asr_finalize {entry.finalize_id}: no confirmation, timed out",
        )
        await self._complete(entry)

    async def _cut(
        self, entry: _Finalize, connection: Reson8Connection
    ) -> None:
        """Send the audio up to this finalize, then its flush, in one write."""
        if entry.done:
            return
        if not await connection.flush(entry.seq, self._take_batch()):
            await self._complete(entry)

    async def _complete(self, entry: _Finalize) -> None:
        if entry.done:
            return
        entry.done = True
        if entry in self._pending:
            self._pending.remove(entry)
        if entry in self._cuts:
            self._cuts.remove(entry)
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

    async def _on_confirmation(self, flush_id: Any) -> None:
        if flush_id not in [entry.seq for entry in self._pending]:
            self.ten_env.log_info(
                f"flush_confirmation {flush_id!r} matches nothing pending",
            )
            return
        # Confirmations arrive in order; one also covers every finalize before it.
        while self._pending:
            entry = self._pending[0]
            await self._complete(entry)
            if entry.seq == flush_id:
                return

    # ---------- results ----------

    async def _on_message(
        self, connection: Reson8Connection, message: dict[str, Any]
    ) -> None:
        if connection is not self._live:
            return
        kind = message.get("type")
        self.ten_env.log_info(
            f"vendor_message: type={kind} final={message.get('is_final')} "
            f"text_len={len(str(message.get('text') or ''))} id={message.get('id')}",
            category=LOG_CATEGORY_VENDOR,
        )
        try:
            if kind == "transcript":
                await self._on_transcript(message)
            elif kind == "flush_confirmation":
                await self._on_confirmation(message.get("id"))
        except Exception as e:
            self.ten_env.log_error(
                f"vendor_message {kind} not handled: {type(e).__name__}: {e}",
            )

    def _real_ms(self, vendor_ms: Any) -> int:
        offset = self._origin_ms + int(vendor_ms or 0)
        return int(self.audio_timeline.get_audio_duration_before_time(offset))

    def _words(self, message: dict[str, Any], final: bool) -> list[ASRWord]:
        return [
            ASRWord(
                word=str(word.get("text") or ""),
                start_ms=self._real_ms(word.get("start_ms")),
                duration_ms=int(word.get("duration_ms") or 0),
                stable=final,
            )
            for word in message.get("words") or []
            if isinstance(word, dict)
        ]

    async def _on_transcript(self, message: dict[str, Any]) -> None:
        assert self.session is not None
        final = message.get("is_final") is True
        detected = str(message.get("language") or "")
        if final and detected:
            self._detected_language = report_language(detected)
        text = str(message.get("text") or "").strip()
        if text:
            await self.send_asr_result(
                ASRResult(
                    text=text,
                    final=final,
                    start_ms=self._real_ms(message.get("start_ms")),
                    duration_ms=int(message.get("duration_ms") or 0),
                    language=self.session.reported_language
                    or self._detected_language,
                    words=self._words(message, final),
                ),
            )
        if final:
            # A finalize made while disconnected sent no flush; a final on the
            # new connection is the first sign its audio was transcribed.
            for entry in [e for e in self._pending if e.flushless]:
                await self._complete(entry)
