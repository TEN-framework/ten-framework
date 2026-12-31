import asyncio
import copy
import json
import os
import re
import time
from collections import Counter, deque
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
from ten_ai_base.utils import redact_json, redact_url
from ten_ai_base.message import (
    ModuleError,
    ModuleErrorCode,
    ModuleErrorVendorInfo,
)
from ten_runtime import AsyncTenEnv, AudioFrame, Data

from .config import AirCapsConfig, Session, report_language
from .connection import AirCapsConnection, SessionRefusedError, lookup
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
    FATAL_VENDOR_CODES,
    MODULE_NAME_ASR,
    RECONNECT_MAX_DELAY_S,
    SAMPLE_RATE,
    VENDOR,
)
from .reconnect_manager import ReconnectBudget

STOP_TIMEOUT_S = 2.0
# Close codes the vendor uses for a request that fails the same way every time.
FATAL_CLOSE_CODES = frozenset({4400, 4401})
# Text the vendor settles on after a final: closing punctuation, then the space
# before the next sentence. It belongs to the turn already sent.
_CARRY_OVER = re.compile(r"^[\s.?!。？！,，]+")
_BEARER = re.compile(r"(?i)\bbearer\s+\S+")


@dataclass
class _Finalize:
    """One asr_finalize, completed exactly once."""

    finalize_id: str | None
    flushless: bool
    done: bool = False
    timer: asyncio.Task[None] | None = None
    # Index of the last audio frame received before this finalize.
    target: int = 0
    # Echoed in asr_finalize_end: later audio may carry another session.
    metadata: dict[str, Any] | None = None
    # User audio sent up to this finalize, in ms: where its turn ends.
    end_ms: int | None = None
    # Frames received in total before this finalize, connected or not.
    seen: int = 0


class AirCapsASRExtension(AsyncASRBaseExtension):
    def __init__(self, name: str):
        super().__init__(name)
        self.config: AirCapsConfig | None = None
        self.session: Session | None = None
        self._init_error: str | None = None
        self._connection: AirCapsConnection | None = None
        # The one connection whose callbacks are acted on, published or not.
        self._live: AirCapsConnection | None = None
        self._last_url: str | None = None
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
        # Each session's transcript starts empty: characters already sent as
        # finals, and the user audio (ms) sent when the current turn began.
        self._committed = 0
        self._turn_start_ms = 0
        # Ordering barrier for finalize, counted per connection generation.
        self._generation = 0
        self._frames_in = 0
        # Every frame received, and every frame the base class has handled
        # (sent, buffered or dropped), across connections.
        self._frames_seen = 0
        self._frames_consumed = 0
        self._frames_handled = 0
        # id(frame) -> (connection generation, frame index on that connection)
        self._stamps: dict[int, tuple[int, int]] = {}
        # Finalizes waiting for their last frame to be handed to the writer.
        self._cuts: deque[_Finalize] = deque()
        # Finalizes sent, answered in order by one final each.
        self._sent: deque[_Finalize] = deque()
        self._pending: deque[_Finalize] = deque()

    # ---------- configuration ----------

    @override
    async def on_init(self, ten_env: AsyncTenEnv) -> None:
        await super().on_init(ten_env)
        config_json, _ = await ten_env.get_property_to_json("")
        try:
            self.config = AirCapsConfig.model_validate_json(config_json or "{}")
            self.session = self.config.build()
        except Exception as e:
            self._init_error = self._clean(str(e))
            ten_env.log_error(f"invalid AirCaps config: {self._init_error}")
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
            f"start: {json.dumps(redact_json(self.session.start))}, "
            f"lookup: {redact_url(self.session.lookup_url)}, "
            f"url: {redact_url(self.session.url) if self.session.url else 'looked up'}",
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
            "language": self.session.language,
            "url": redact_url(connection.url) if connection else "",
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
                "AirCaps api_key is required",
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
        assert self.config is not None
        connection = AirCapsConnection(
            session,
            self.config.api_key(),
            lambda message: self._on_message(connection, message),
            lambda code, reason, clean, vendor_code: self._on_closed(
                connection, code, reason, clean, vendor_code
            ),
        )
        self._live = connection
        self._connect_started = time.monotonic()
        try:
            url, fallback = await lookup(
                session, self.config.api_key(), self._last_url
            )
            if fallback:
                self.ten_env.log_warn(
                    f"vendor_status_changed: {self._clean(fallback)}; using {url}",
                    category=LOG_CATEGORY_VENDOR,
                )
            await connection.open(url)
        except Exception as e:
            if self._live is connection:
                self._live = None
            await self._on_connect_failed(e)
            return
        if not session.url:
            self._last_url = url
        self._opened_at = time.monotonic()
        self._generation += 1
        self._frames_in = self._frames_handled = 0
        self._stamps.clear()
        self._cuts.clear()
        self._committed = 0
        self._turn_start_ms = self._user_ms()
        await self._drain_buffer(connection)
        if not connection.is_open():
            return  # its close is reported by _on_closed
        if self._stopping:
            await connection.close(CLOSE_TIMEOUT_S)
            await self.on_disconnected(message="stopped")
            return
        self._connection = connection
        self.ten_env.log_info(
            f"vendor_status_changed: ready on {redact_url(url)}",
            category=LOG_CATEGORY_VENDOR,
        )
        await self.on_connected()
        self._budget.refill()
        await self.send_connect_delay_metrics(
            int((self._opened_at - self._connect_started) * 1000),
        )

    async def _on_connect_failed(self, e: Exception) -> None:
        if isinstance(e, SessionRefusedError):
            message = self._clean(e.message)
            fatal = (
                e.status in FATAL_HTTP_STATUSES
                or e.code in FATAL_VENDOR_CODES
                or e.close_code in FATAL_CLOSE_CODES
            )
            code = e.code or str(e.status or e.close_code or "connect_failed")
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
        connection: AirCapsConnection,
        code: int | None,
        reason: str,
        clean: bool,
        vendor_code: str,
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
        fatal = (
            vendor_code in FATAL_VENDOR_CODES
            or code in FATAL_CLOSE_CODES
            or self._fast_closes >= FAST_CLOSE_LIMIT
        )
        if fatal:
            self._fatal = True
        message = self._clean(reason or "closed")
        if self._fast_closes >= FAST_CLOSE_LIMIT:
            message = f"closed within {FAST_CLOSE_S:g} s of opening {FAST_CLOSE_LIMIT} times: {message}"
        self.ten_env.log_warn(
            f"vendor_status_changed: closed {code} {vendor_code} {message}",
            category=LOG_CATEGORY_VENDOR,
        )
        # A completed closing handshake (the session limit, a server drain) is
        # not an error; it still reconnects.
        if fatal or not clean:
            await self._report(
                message, fatal=fatal, code=vendor_code or str(code or 1006)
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
        await self._complete_all()
        connection = self._connection
        if connection is not None:
            await self._send_batch(connection)
            await connection.close(STOP_TIMEOUT_S)
            self._connection = None
        # One still being opened when its task was cancelled: it holds a
        # vendor session (one per account by default) until closed.
        opening, self._live = self._live, None
        if opening is not None and opening is not connection:
            await opening.close(STOP_TIMEOUT_S)

    # ---------- audio ----------

    def _user_ms(self) -> int:
        return int(self.audio_timeline.total_user_audio_duration)

    @override
    async def on_audio_frame(
        self,
        ten_env: AsyncTenEnv,
        audio_frame: AudioFrame,
    ) -> None:
        # Stamp before the base queues the frame: a finalize is sent right
        # after the last frame stamped before it, and before any later one.
        self._frames_seen += 1
        if self.is_connected() and audio_frame.get_buf():
            self._frames_in += 1
            self._stamps[id(audio_frame)] = (self._generation, self._frames_in)
        else:
            self._stamps.pop(id(audio_frame), None)
        await super().on_audio_frame(ten_env, audio_frame)

    async def _drain_buffer(self, connection: AirCapsConnection) -> None:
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

    async def _push(self, connection: AirCapsConnection, data: bytes) -> bool:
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
        return True

    @override
    async def _handle_audio_frame(
        self, ten_env: AsyncTenEnv, audio_frame: AudioFrame
    ) -> None:
        await super()._handle_audio_frame(ten_env, audio_frame)
        self._frames_consumed += 1
        await self._release_cuts()

    async def _release_cuts(self) -> None:
        """Send each finalize once every frame received before it is handled.

        A frame that arrived while disconnected is still in the base class's
        queue when the connection returns; it carries no stamp, so the count of
        frames handled is what keeps a finalize behind it.
        """
        connection = self._connection
        while (
            connection is not None
            and self._cuts
            and self._cuts[0].target <= self._frames_handled
            and self._cuts[0].seen <= self._frames_consumed
        ):
            await self._cut(self._cuts.popleft(), connection)

    async def _send_batch(self, connection: AirCapsConnection) -> bool:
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
        connected = self.is_connected()
        metadata = copy.deepcopy(self._finalize_metadata or self.metadata or {})
        if session_id is not None:
            metadata.setdefault("session_id", session_id)
        entry = _Finalize(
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
        entry.seen = self._frames_seen
        self._cuts.append(entry)
        await self._release_cuts()

    def _timeout_s(self) -> float:
        assert self.config is not None
        return max(0, self.config.finalize_timeout_ms) / 1000

    async def _deadline(self, entry: _Finalize) -> None:
        await asyncio.sleep(self._timeout_s())
        self.ten_env.log_warn(
            f"asr_finalize {entry.finalize_id}: no final, timed out",
        )
        await self._complete(entry)

    async def _cut(
        self, entry: _Finalize, connection: AirCapsConnection
    ) -> None:
        """Send the audio up to this finalize, then the finalize, in one write."""
        if entry.done:
            return
        data = self._take_batch()
        entry.end_ms = self._user_ms()
        self._sent.append(entry)
        if not await connection.finalize(data):
            self._sent.remove(entry)
            await self._complete(entry)

    async def _complete(self, entry: _Finalize) -> None:
        if entry.done:
            return
        entry.done = True
        # A finalize already on the wire keeps its place in _sent even when it
        # times out: the final that answers it late must not answer the next.
        for queue in (self._pending, self._cuts):
            if entry in queue:
                queue.remove(entry)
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
        self._sent.clear()
        for entry in list(self._pending):
            await self._complete(entry)

    # ---------- results ----------

    async def _on_message(
        self, connection: AirCapsConnection, message: dict[str, Any]
    ) -> None:
        if connection is not self._live:
            return
        kind = message.get("type")
        if kind != "transcript":
            if kind not in ("pong",):
                self.ten_env.log_info(
                    f"vendor_message: type={kind}",
                    category=LOG_CATEGORY_VENDOR,
                )
            return
        try:
            await self._on_transcript(message)
        except Exception as e:
            self.ten_env.log_error(
                f"vendor_result not handled: {type(e).__name__}: {e}",
            )

    def _language(self, message: dict[str, Any]) -> str:
        assert self.session is not None
        if self.session.reported_language:
            return self.session.reported_language
        tokens = message.get("token_languages")
        if not isinstance(tokens, list):
            return ""
        counts = Counter(
            str(token[1])
            for token in tokens
            if isinstance(token, list) and len(token) > 1 and token[1]
        )
        return report_language(counts.most_common(1)[0][0]) if counts else ""

    async def _on_transcript(self, message: dict[str, Any]) -> None:
        final = message.get("is_final") is True
        text = str(message.get("text") or "")
        turn = _CARRY_OVER.sub("", text[self._committed :]).strip()
        # The finalize this final answers: the oldest one on the wire. A final
        # the vendor ended itself answers none.
        answers = (
            self._sent[0]
            if final and message.get("end_of_turn") is not True and self._sent
            else None
        )
        end_ms = self._user_ms()
        if answers is not None and answers.end_ms is not None:
            end_ms = max(self._turn_start_ms, answers.end_ms)
        if turn:
            info: dict[str, Any] = {"vendor": VENDOR}
            for key in ("end_of_turn", "reason", "end_of_turn_confidence"):
                if key in message:
                    info[key] = message[key]
            await self.send_asr_result(
                ASRResult(
                    text=turn,
                    final=final,
                    # The vendor sends no timings: a turn spans the user audio
                    # sent since the previous final.
                    start_ms=self._turn_start_ms,
                    duration_ms=max(1, end_ms - self._turn_start_ms),
                    language=self._language(message),
                    words=[],
                    metadata={"asr_info": info},
                ),
            )
        if not final:
            return
        self._committed = len(text)
        self._turn_start_ms = end_ms
        if answers is not None:
            self._sent.popleft()
            await self._complete(answers)
        # A finalize made while disconnected sent nothing; a final on the new
        # connection is the first sign its audio was transcribed.
        for entry in [e for e in self._pending if e.flushless]:
            await self._complete(entry)
