import asyncio
import copy
import json
import os
import re
import time
from dataclasses import dataclass, field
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
from ten_ai_base.utils import redact_json, redact_url
from ten_ai_base.message import (
    ModuleError,
    ModuleErrorCode,
    ModuleErrorVendorInfo,
)
from ten_runtime import AsyncTenEnv, AudioFrame, Data

from .config import MuseConfig, Session
from .connection import MuseConnection, SessionRefusedError
from .const import (
    AUDIO_BUFFER_BYTE_LIMIT,
    BATCH_BYTES,
    BYTES_PER_MS,
    CLOSE_TIMEOUT_S,
    DEFAULT_RECONNECT_MAX_ATTEMPTS,
    DUMP_FILE_NAME,
    FAST_CLOSE_LIMIT,
    FAST_CLOSE_S,
    FATAL_CLOSE_CODES,
    FATAL_ERROR_CODES,
    FATAL_ERROR_TYPES,
    FATAL_HTTP_STATUSES,
    MODULE_NAME_ASR,
    RECONNECT_MAX_DELAY_S,
    SAMPLE_RATE,
    VENDOR,
)
from .reconnect_manager import ReconnectBudget

STOP_TIMEOUT_S = 2.0
_BEARER = re.compile(r"(?i)\bbearer\s+\S+")


@dataclass
class _Turn:
    """One vendor turn, from speechStart (or its first words) to speechComplete."""

    start_ms: int
    text: str = ""


@dataclass
class _Finalize:
    """One asr_finalize, completed exactly once."""

    finalize_id: str | None
    metadata: dict[str, Any] | None
    # The vendor turns still open when it was asked for; it completes when
    # each has its final.
    waiting: set[int] = field(default_factory=set)
    done: bool = False
    timer: asyncio.Task[None] | None = None


class MuseASRExtension(AsyncASRBaseExtension):
    def __init__(self, name: str):
        super().__init__(name)
        self.config: MuseConfig | None = None
        self.session: Session | None = None
        self._init_error: str | None = None
        self._connection: MuseConnection | None = None
        # The one connection whose callbacks are acted on, published or not.
        self._live: MuseConnection | None = None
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
        self._batch = bytearray()
        # Audio sent to earlier connections, in ms on the timeline the vendor
        # sees (user audio and silence): where this connection's clock starts.
        self._provider_base = 0
        # Open vendor turns by turn id, and turns already given a final.
        self._turns: dict[int, _Turn] = {}
        self._finished: set[int] = set()
        self._current: int | None = None
        self._unnamed = 0
        # A final went out since the last finalize.
        self._final_unclaimed = False
        self._pending: list[_Finalize] = []

    # ---------- configuration ----------

    @override
    async def on_init(self, ten_env: AsyncTenEnv) -> None:
        await super().on_init(ten_env)
        config_json, _ = await ten_env.get_property_to_json("")
        try:
            self.config = MuseConfig.model_validate_json(config_json or "{}")
            self.session = self.config.build()
        except Exception as e:
            self._init_error = self._clean(str(e))
            ten_env.log_error(f"invalid Muse config: {self._init_error}")
            await self._report(
                self._init_error, fatal=True, code="invalid_config"
            )
            return
        self._budget.base_delay_s = (
            max(0, self.config.reconnect_delay_ms) / 1000
        )
        self._budget.max_attempts = self.config.reconnect_max_attempts
        ten_env.log_info(
            f"config: dump={self.config.dump}, "
            f"finalize_timeout_ms={self.config.finalize_timeout_ms}, "
            f"reconnect_max_attempts={self.config.reconnect_max_attempts}, "
            f"handshake: {json.dumps(redact_json(self.session.handshake))}, "
            f"url: {redact_url(self.session.url)}",
            category=LOG_CATEGORY_KEY_POINT,
        )
        for warning in self.session.warnings:
            ten_env.log_warn(warning)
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
        connection = self._live or self._connection
        return {
            "model": self.session.model,
            "language_bias": list(self.session.language_bias),
            "url": redact_url(self.session.url),
            "session_id": connection.session_id if connection else "",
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
        """Remove the API key, and any bearer token, from a message."""
        key = self.config.api_key() if self.config is not None else ""
        if len(key) >= 4:
            text = text.replace(key, "***")
        return _BEARER.sub("Bearer ***", text)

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
                "Muse api_key is required",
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

    def _timeline_ms(self) -> int:
        timeline = self.audio_timeline
        return int(
            timeline.total_user_audio_duration
            + timeline.total_silence_audio_duration
        )

    async def _open(self, session: Session) -> None:
        assert self.config is not None
        connection = MuseConnection(
            session,
            self.config.api_key(),
            lambda message: self._on_message(connection, message),
            lambda code, reason, clean, error_type, error_code: self._on_closed(
                connection, code, reason, clean, error_type, error_code
            ),
            lambda ms: self._on_silence(connection, ms),
        )
        self._live = connection
        self._connect_started = time.monotonic()
        try:
            await connection.open()
        except Exception as e:
            if self._live is connection:
                self._live = None
            await self._on_connect_failed(e)
            return
        self._opened_at = time.monotonic()
        # Partial audio of the last connection never reached it.
        self._batch.clear()
        self._provider_base = self._timeline_ms()
        # Turn ids restart with every session.
        self._turns.clear()
        self._finished.clear()
        self._current = None
        await self._drain_buffer(connection)
        if not connection.is_open():
            return  # its close is reported by _on_closed
        if self._stopping:
            await connection.close(CLOSE_TIMEOUT_S)
            await self.on_disconnected(message="stopped")
            return
        self._connection = connection
        self.ten_env.log_info(
            f"vendor_status_changed: session {connection.session_id} on "
            f"{redact_url(connection.url)}",
            category=LOG_CATEGORY_VENDOR,
        )
        await self.on_connected()
        self._budget.refill()
        await self.send_connect_delay_metrics(
            int((self._opened_at - self._connect_started) * 1000),
        )

    @staticmethod
    def _is_fatal(
        error_type: str, error_code: str, close_code: int | None
    ) -> bool:
        return (
            error_type in FATAL_ERROR_TYPES
            or error_code in FATAL_ERROR_CODES
            or close_code in FATAL_CLOSE_CODES
        )

    async def _on_connect_failed(self, e: Exception) -> None:
        if isinstance(e, SessionRefusedError):
            message = self._clean(e.message)
            fatal = e.status in FATAL_HTTP_STATUSES or self._is_fatal(
                e.error_type, e.code, e.close_code
            )
            code = (
                e.code
                or e.error_type
                or str(e.status or e.close_code or "connect_failed")
            )
        else:
            message = self._clean(f"{type(e).__name__}: {e}")
            fatal = False
            code = "connect_failed"
        if fatal:
            self._fatal = True
        self.ten_env.log_error(
            f"vendor_error: connect failed: {code} {message}"
        )
        await self._report(message, fatal=fatal, code=code)
        await self.on_disconnected(message=message)
        if not fatal:
            self._schedule_reconnect()

    async def _on_closed(
        self,
        connection: MuseConnection,
        code: int | None,
        reason: str,
        clean: bool,
        error_type: str,
        error_code: str,
    ) -> None:
        if connection is not self._live:
            return  # a connection already replaced
        self._live = None
        self._connection = None
        await self._complete_all()
        if self._stopping:
            await self.on_disconnected(message="stopped")
            return
        lived = time.monotonic() - self._opened_at
        self._fast_closes = self._fast_closes + 1 if lived < FAST_CLOSE_S else 0
        fatal = (
            self._is_fatal(error_type, error_code, code)
            or self._fast_closes >= FAST_CLOSE_LIMIT
        )
        if fatal:
            self._fatal = True
        message = self._clean(reason or "closed")
        if self._fast_closes >= FAST_CLOSE_LIMIT:
            message = f"closed within {FAST_CLOSE_S:g} s of opening {FAST_CLOSE_LIMIT} times: {message}"
        self.ten_env.log_warn(
            f"vendor_status_changed: closed {code} {error_type} {error_code} {message}",
            category=LOG_CATEGORY_VENDOR,
        )
        # A normal close the vendor started (the session time limit) is not
        # an error; it still reconnects.
        if fatal or not clean:
            await self._report(
                message,
                fatal=fatal,
                code=error_code or error_type or str(code or 1006),
            )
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
        connection = self._connection
        if connection is not None:
            await self._send_batch(connection)
            # Ends the stream: the last results still arrive before it closes.
            await connection.close(STOP_TIMEOUT_S)
            self._connection = None
        # One still being opened when its task was cancelled.
        opening, self._live = self._live, None
        if opening is not None and opening is not connection:
            await opening.close(STOP_TIMEOUT_S)
        await self._complete_all()

    # ---------- audio ----------

    def _on_silence(self, connection: MuseConnection, ms: int) -> None:
        if connection is self._live:
            self.audio_timeline.add_silence_audio(ms)

    async def _drain_buffer(self, connection: MuseConnection) -> None:
        """Send the audio kept during the outage before the connection is published.

        Live frames see no connection until the buffer is empty, so they join
        its end and stay behind it.
        """
        while not self._stopping:
            try:
                frame = self.buffered_frames.get_nowait()
            except asyncio.QueueEmpty:
                self.buffered_frames_size = 0
                return
            data = bytes(frame.get_buf())
            self.buffered_frames_size -= len(data)
            self._take_frame_metadata(frame)
            if not await self._push(connection, data):
                return

    def _take_frame_metadata(self, frame: AudioFrame) -> None:
        """What the base class records from a live frame, for a buffered one:
        results for audio that only ever waited in the buffer carry its session.
        """
        raw, _ = frame.get_property_to_json("metadata")
        if not raw:
            return
        try:
            metadata = json.loads(raw)
        except json.JSONDecodeError:
            return
        if isinstance(metadata, dict):
            self.metadata = metadata
            self.session_id = metadata.get("session_id", self.session_id)

    async def _push(self, connection: MuseConnection, data: bytes) -> bool:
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
        return await self._push(connection, bytes(frame.get_buf()))

    async def _send_batch(self, connection: MuseConnection) -> bool:
        """Send the batched audio, padded to whole samples, onto the timeline."""
        if not self._batch:
            return True
        if len(self._batch) % 2:
            self._batch.append(0)
        data = bytes(self._batch)
        self._batch.clear()
        self.audio_timeline.add_user_audio(len(data) // BYTES_PER_MS)
        return await connection.send_audio(data)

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
        """The vendor decides where a turn ends and takes no request to end
        one, so a finalize completes when every turn open now has its final:
        at once when none is open.
        """
        metadata = copy.deepcopy(self._finalize_metadata or self.metadata or {})
        if session_id is not None:
            metadata.setdefault("session_id", session_id)
        entry = _Finalize(self.finalize_id, metadata)
        # The vendor ended the turn and its final went out before this
        # finalize: nothing was left to wait for, so the time to the last
        # word is 0.
        answered, self._final_unclaimed = self._final_unclaimed, False
        connection = self._connection
        if (
            self._refusal() is not None
            or connection is None
            or not self.is_connected()
            or not self._turns
        ):
            if not self._turns:
                # No final of a later turn answers this finalize.
                self.last_finalize_time = None
                if answered:
                    await self._send_metrics_ttlw(0)
            await self._complete(entry)
            return
        # The tail of the turn goes now, not with the next batch.
        await self._send_batch(connection)
        entry.waiting = set(self._turns)
        self._pending.append(entry)
        entry.timer = asyncio.create_task(self._deadline(entry))

    def _timeout_s(self) -> float:
        assert self.config is not None
        return max(0, self.config.finalize_timeout_ms) / 1000

    async def _deadline(self, entry: _Finalize) -> None:
        await asyncio.sleep(self._timeout_s())
        self.ten_env.log_warn(
            f"asr_finalize {entry.finalize_id}: no final, timed out",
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

    async def _turn_finished(self, turn_id: int) -> None:
        for entry in list(self._pending):
            entry.waiting.discard(turn_id)
            if not entry.waiting:
                await self._complete(entry)

    # ---------- results ----------

    def _real_ms(self, value: Any) -> int:
        """A vendor audio position (ms since this connection opened) on the
        user's audio timeline: injected silence removed, dropped audio added.
        """
        try:
            vendor_ms = int(value)
        except (TypeError, ValueError):
            return self._user_ms()
        return int(
            self.audio_timeline.get_audio_duration_before_time(
                self._provider_base + max(0, vendor_ms)
            )
        )

    def _user_ms(self) -> int:
        return int(self.audio_timeline.get_total_user_audio_duration())

    async def _on_message(
        self, connection: MuseConnection, message: dict[str, Any]
    ) -> None:
        if connection is not self._live:
            return
        kind = message.get("type")
        try:
            match kind:
                case "speechStart":
                    self._on_speech_start(message)
                case "transcript":
                    await self._on_transcript(message)
                case "speechComplete":
                    await self._on_speech_complete(message)
                case "speechEnd" | "audioProgress":
                    pass
                case _:
                    self.ten_env.log_info(
                        f"vendor_message: type={kind}",
                        category=LOG_CATEGORY_VENDOR,
                    )
        except Exception as e:
            self.ten_env.log_error(
                f"vendor_result not handled: {type(e).__name__}: {e}",
            )

    @staticmethod
    def _turn_id(message: dict[str, Any]) -> int | None:
        value = message.get("turnId")
        if isinstance(value, bool):
            return None
        try:
            return int(value)
        except (TypeError, ValueError):
            return None

    def _on_speech_start(self, message: dict[str, Any]) -> None:
        turn_id = self._turn_id(message)
        if turn_id is None or turn_id in self._finished:
            return
        start_ms = self._real_ms(message.get("audioProcessedMs"))
        self._turns.setdefault(turn_id, _Turn(start_ms))
        self._current = turn_id

    async def _on_transcript(self, message: dict[str, Any]) -> None:
        """A partial of the turn opened last; the text so far, not a delta."""
        text = str(message.get("transcript") or "").strip()
        turn_id = self._current
        if turn_id is None or turn_id not in self._turns:
            if not text:
                return
            # Words before any speechStart: a turn of their own.
            self._unnamed += 1
            turn_id = -self._unnamed
            self._turns[turn_id] = _Turn(
                self._real_ms(message.get("audioProcessedMs"))
            )
            self._current = turn_id
        turn = self._turns[turn_id]
        if message.get("final") is True:
            # The end of the stream ends the open turn without speechComplete.
            await self._finish(
                turn_id, text or turn.text, message.get("audioProcessedMs")
            )
            return
        if not text or text == turn.text:
            return
        turn.text = text
        await self._send(turn, text, message.get("audioProcessedMs"), False)

    async def _on_speech_complete(self, message: dict[str, Any]) -> None:
        turn_id = self._turn_id(message)
        if turn_id is None or turn_id in self._finished:
            return
        if turn_id not in self._turns:
            self._turns[turn_id] = _Turn(self._user_ms())
        text = str(message.get("transcript") or "").strip()
        await self._finish(turn_id, text, message.get("audioProcessedMs"))

    async def _finish(self, turn_id: int, text: str, end: Any) -> None:
        turn = self._turns.pop(turn_id)
        self._finished.add(turn_id)
        if self._current == turn_id:
            self._current = None
        if text:
            await self._send(turn, text, end, True)
            self._final_unclaimed = True
        await self._turn_finished(turn_id)

    async def _send(
        self, turn: _Turn, text: str, end: Any, final: bool
    ) -> None:
        assert self.session is not None
        end_ms = max(turn.start_ms, self._real_ms(end))
        await self.send_asr_result(
            ASRResult(
                text=text,
                final=final,
                start_ms=turn.start_ms,
                duration_ms=max(1, end_ms - turn.start_ms),
                language=self.session.reported_language,
                words=[],
                metadata={"asr_info": {"vendor": VENDOR}},
            ),
        )
