#
# This file is part of TEN Framework, an open source project.
# Licensed under the Apache License, Version 2.0.
# See the LICENSE file for more information.
#
"""WebSocket client for Shisa AI streaming TTS.

Protocol (wss://api.shisa.ai/ws/tts/realtime, docs.shisa.ai/en/tts/websocket):
  * Authenticate the upgrade with ``Authorization: Bearer <key>``.
  * Send one ``session.update`` (voice, format, rate); wait for
    ``session.created``.
  * Send ``tts.speak`` with complete text. Receive ``tts.audio.start``, raw
    binary audio frames, ``tts.audio.done`` and finally ``tts.usage``.
  * Only one synthesis may run per session. A request that reached the
    backend ends with ``tts.usage``; one rejected earlier ends with
    ``tts.error``. ``backend_request_failed`` is followed by ``tts.usage``.
  * There is no cancel message, so a flush closes the socket.

The socket is opened at startup and replaced in the background whenever it
closes, so a ready session normally exists before text arrives.
"""

from __future__ import annotations

import asyncio
import json
import re
import time
from typing import Any, AsyncIterator, Awaitable, Callable

import websockets
from websockets.asyncio.client import ClientConnection
from websockets.exceptions import ConnectionClosed, InvalidStatus
from websockets.protocol import State

from ten_ai_base.const import LOG_CATEGORY_VENDOR
from ten_runtime import AsyncTenEnv

from .config import MAX_TEXT_CHARS, ShisaTTSConfig

EVENT_TTS_RESPONSE = 1
EVENT_TTS_END = 2
EVENT_TTS_ERROR = 3
EVENT_TTS_TTFB_METRIC = 5

# One deadline covers TCP/TLS, the upgrade and session.created.
HANDSHAKE_TIMEOUT = 10.0
# Longest wait for the next message of a running synthesis.
RECV_TIMEOUT = 30.0
CLOSE_TIMEOUT = 1.0
RECONNECT_BASE_DELAY = 0.5
RECONNECT_MAX_DELAY = 30.0

# Upgrade statuses that retrying cannot fix.
_FATAL_HTTP_STATUSES = {400, 401, 402, 403, 404}
# Access, plan, funding and session settings the voice or key cannot use.
# Shisa documents these as "do not retry", whatever the HTTP status
# (free_allowance_exhausted arrives as a 429).
_FATAL_CODES = {
    "invalid_api_key",
    "insufficient_balance",
    "free_allowance_exhausted",
    "model_not_in_plan",
    "model_access_denied",
    "ws_origin_denied",
    "unknown_service",
    "missing_voice_id",
    "unknown_voice_id",
    "service_access_denied",
    "unsupported_audio_format",
    "unsupported_sample_rate",
    "unsupported_audio_transport",
    "unsupported_streaming_format",
    "invalid_session",
    "session_not_configured",
}
_SENTENCE_END = re.compile(r"(?<=[.!?。！？;；,，、])\s*")

StatusCallback = Callable[[str, int, str], Awaitable[None]]


class ShisaTTSError(Exception):
    def __init__(self, message: str, fatal: bool = False, code: str = ""):
        super().__init__(message)
        self.message = message
        self.fatal = fatal
        self.code = code


def split_text(text: str, limit: int = MAX_TEXT_CHARS) -> list[str]:
    """Split text into pieces of at most ``limit`` characters.

    Prefers sentence punctuation, then whitespace, then a hard cut.
    Whitespace-only input yields no pieces.
    """
    text = text.strip()
    if not text:
        return []
    if len(text) <= limit:
        return [text]
    pieces: list[str] = []
    current = ""
    for sentence in (s for s in _SENTENCE_END.split(text) if s):
        if len(current) + len(sentence) <= limit:
            current += sentence
            continue
        if current.strip():
            pieces.append(current.strip())
        current = ""
        while len(sentence) > limit:
            cut = sentence.rfind(" ", 0, limit + 1)
            if cut <= 0:
                cut = limit
            pieces.append(sentence[:cut].strip())
            sentence = sentence[cut:]
        current = sentence
    if current.strip():
        pieces.append(current.strip())
    return [piece for piece in pieces if piece]


def _usable(ws: ClientConnection | None) -> bool:
    return ws is not None and ws.state is State.OPEN


def _error_detail(response: Any) -> tuple[str, str]:
    """Return (code, message) from a rejected upgrade's JSON body."""
    body = bytes(getattr(response, "body", b"") or b"")
    try:
        payload = json.loads(body)
        error = payload.get("error", {})
        if isinstance(error, dict):
            return str(error.get("code") or ""), str(error.get("message") or "")
    except (ValueError, AttributeError):
        pass
    return "", body.decode("utf-8", errors="replace")[:200]


class ShisaTTSClient:
    """Shisa TTS over one reusable session, replaced in the background."""

    def __init__(
        self,
        config: ShisaTTSConfig,
        ten_env: AsyncTenEnv,
        on_status: StatusCallback | None = None,
    ):
        self.config = config
        self.ten_env = ten_env
        self._on_status = on_status
        self._ws: ClientConnection | None = None
        self._stopped = False
        self._fatal: ShisaTTSError | None = None
        # Bumped by cancel()/stop(): an older get() must not send or yield.
        self._generation = 0
        self._speak_count = 0
        self._connect_lock = asyncio.Lock()
        self._reconnect_task: asyncio.Task | None = None
        self._tasks: set[asyncio.Task] = set()
        self._sent_ts: float | None = None
        self._ttfb_sent = False

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------
    async def start(self) -> None:
        """Open the first session so it is ready before the first text."""
        try:
            await self._connect()
        except ShisaTTSError as error:
            if error.fatal:
                raise
            self.ten_env.log_warn(
                f"Shisa TTS initial connect failed, retrying: {error.message}",
                category=LOG_CATEGORY_VENDOR,
            )
            self._schedule_reconnect()

    async def stop(self) -> None:
        self._stopped = True
        self._generation += 1
        task = self._reconnect_task
        self._reconnect_task = None
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        ws, self._ws = self._ws, None
        if ws is not None:
            await self._close_quietly(ws)
        for pending in list(self._tasks):
            pending.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks.clear()

    async def cancel(self) -> None:
        """Stop the running synthesis and drop its unread audio.

        Shisa has no cancel message, so the session is closed; the watcher
        then opens a fresh one for the next request.
        """
        self._generation += 1
        self.reset_ttfb()
        ws, self._ws = self._ws, None
        if ws is not None:
            # The generation bump already stops the request from yielding;
            # do not wait for the peer's close handshake.
            self._spawn(self._close_quietly(ws))

    def reset_ttfb(self) -> None:
        self._sent_ts = None
        self._ttfb_sent = False

    # ------------------------------------------------------------------
    # Synthesis
    # ------------------------------------------------------------------
    async def get(
        self, text: str
    ) -> AsyncIterator[tuple[bytes | int | ShisaTTSError | None, int]]:
        """Synthesize one text input and yield (payload, event) pairs."""
        pieces = split_text(text)
        if not pieces:
            yield None, EVENT_TTS_END
            return
        generation = self._generation
        for piece in pieces:
            async for payload, event in self._synthesize(piece, generation):
                yield payload, event
                if event == EVENT_TTS_ERROR:
                    return
            if generation != self._generation:
                return
        yield None, EVENT_TTS_END

    async def _synthesize(
        self, text: str, generation: int
    ) -> AsyncIterator[tuple[bytes | int | ShisaTTSError, int]]:
        retried = False
        while True:
            try:
                ws = await self._ready_socket()
            except ShisaTTSError as error:
                yield error, EVENT_TTS_ERROR
                return
            if generation != self._generation or self._stopped:
                return

            self._speak_count += 1
            speak_id = f"s{self._speak_count}"
            message = json.dumps(
                {"type": "tts.speak", "id": speak_id, "text": text},
                ensure_ascii=False,
            )
            got_audio = False
            carry = b""
            backend_error: ShisaTTSError | None = None
            try:
                if self._sent_ts is None and not self._ttfb_sent:
                    self._sent_ts = time.monotonic()
                await ws.send(message)
                while True:
                    try:
                        raw = await asyncio.wait_for(
                            ws.recv(), timeout=RECV_TIMEOUT
                        )
                    except asyncio.TimeoutError:
                        await self._discard(ws)
                        yield ShisaTTSError(
                            "Timed out waiting for Shisa TTS audio",
                            code="timeout",
                        ), EVENT_TTS_ERROR
                        return
                    if generation != self._generation:
                        return

                    if isinstance(raw, bytes):
                        # Keep PCM16 samples whole across frame boundaries.
                        data = carry + raw
                        cut = len(data) - (len(data) % 2)
                        carry = data[cut:]
                        if not cut:
                            continue
                        got_audio = True
                        if self._sent_ts is not None and not self._ttfb_sent:
                            self._ttfb_sent = True
                            ttfb_ms = int(
                                (time.monotonic() - self._sent_ts) * 1000
                            )
                            yield ttfb_ms, EVENT_TTS_TTFB_METRIC
                        yield data[:cut], EVENT_TTS_RESPONSE
                        continue

                    event = self._parse(raw)
                    kind = event.get("type")
                    if kind == "tts.audio.start":
                        rate = event.get("sample_rate")
                        if rate and int(rate) != self.config.sample_rate:
                            await self._discard(ws)
                            yield ShisaTTSError(
                                f"Shisa returned {rate} Hz audio but "
                                f"{self.config.sample_rate} Hz was configured",
                                fatal=True,
                                code="sample_rate_mismatch",
                            ), EVENT_TTS_ERROR
                            return
                    elif kind == "tts.usage":
                        if backend_error is not None:
                            yield backend_error, EVENT_TTS_ERROR
                        return
                    elif kind == "tts.error":
                        error = self._vendor_error(event)
                        if error.code == "backend_request_failed":
                            # Final usage follows; read it before the next
                            # speak so the session stays in sync.
                            backend_error = error
                            continue
                        yield error, EVENT_TTS_ERROR
                        return
                    elif kind in ("router.error", "error"):
                        # The router could not handle our message; the
                        # session state is unknown, so start a fresh one.
                        await self._discard(ws)
                        yield self._vendor_error(event), EVENT_TTS_ERROR
                        return
                    # tts.audio.done and unknown events need no action.

            except ConnectionClosed as closed:
                await self._discard(ws)
                if generation != self._generation or self._stopped:
                    return
                if not got_audio and not retried:
                    # Nothing was emitted, so resending on a fresh session
                    # cannot duplicate audio.
                    retried = True
                    self.ten_env.log_warn(
                        f"Shisa TTS session closed before audio ({closed}), "
                        "retrying",
                        category=LOG_CATEGORY_VENDOR,
                    )
                    continue
                yield ShisaTTSError(
                    f"Shisa TTS connection closed: {closed}",
                    code=str(closed.rcvd.code if closed.rcvd else 1006),
                ), EVENT_TTS_ERROR
                return

    def _vendor_error(self, event: dict[str, Any]) -> ShisaTTSError:
        # Router-owned codes nest the code; prefer it to the flat one.
        nested = event.get("error")
        code = str(
            (nested.get("code") if isinstance(nested, dict) else None)
            or event.get("code")
            or "unknown"
        )
        message = str(event.get("message") or "Shisa TTS error")
        self.ten_env.log_error(
            f"vendor_error: Shisa TTS {code}: {message}",
            category=LOG_CATEGORY_VENDOR,
        )
        error = ShisaTTSError(
            f"{code}: {message}", fatal=code in _FATAL_CODES, code=code
        )
        if error.fatal and self._fatal is None:
            # The same key, voice or plan fails again on every session:
            # stop new requests and background reconnects.
            self._fatal = error
        return error

    @staticmethod
    def _parse(raw: str) -> dict[str, Any]:
        try:
            event = json.loads(raw)
        except json.JSONDecodeError:
            return {"type": "unknown"}
        return event if isinstance(event, dict) else {"type": "unknown"}

    # ------------------------------------------------------------------
    # Connection management
    # ------------------------------------------------------------------
    async def _ready_socket(self) -> ClientConnection:
        if self._fatal is not None:
            raise self._fatal
        ws = self._ws
        if _usable(ws):
            return ws
        await self._connect()
        ws = self._ws
        if not _usable(ws):
            raise ShisaTTSError("Shisa TTS connection is not available")
        return ws

    async def _connect(self) -> None:
        async with self._connect_lock:
            if _usable(self._ws) or self._stopped:
                return
            if self._fatal is not None:
                raise self._fatal
            await self._notify("connecting")
            try:
                ws, created = await asyncio.wait_for(
                    self._open_session(), timeout=HANDSHAKE_TIMEOUT
                )
            except ShisaTTSError as error:
                if error.fatal:
                    self._fatal = error
                await self._notify("disconnected", 0, error.message)
                raise
            except InvalidStatus as error:
                status = error.response.status_code
                code, detail = _error_detail(error.response)
                failure = ShisaTTSError(
                    f"Shisa TTS rejected the connection: HTTP {status} "
                    f"{code} {detail}".strip(),
                    fatal=status in _FATAL_HTTP_STATUSES
                    or code in _FATAL_CODES,
                    code=code or str(status),
                )
                if failure.fatal:
                    self._fatal = failure
                await self._notify("disconnected", status, failure.message)
                raise failure from error
            except Exception as error:  # pylint: disable=broad-exception-caught
                await self._notify("disconnected", 0, type(error).__name__)
                raise ShisaTTSError(
                    f"Shisa TTS connect failed: {type(error).__name__}: {error}"
                ) from error

            if self._stopped:
                await self._close_quietly(ws)
                return
            self._ws = ws
            await self._notify("connected")
            self.ten_env.log_info(
                "vendor_status: Shisa TTS session created "
                f"model={created.get('model', '')} "
                f"sample_rate={created.get('sample_rate', '')}",
                category=LOG_CATEGORY_VENDOR,
            )
            # A flush during the handshake needs no handling here: no text
            # is sent until _synthesize re-checks its generation.
            self._spawn(self._watch(ws))

    async def _open_session(self) -> tuple[ClientConnection, dict[str, Any]]:
        ws = await websockets.connect(
            self.config.url,
            additional_headers=self.config.auth_headers(),
            open_timeout=None,
            close_timeout=CLOSE_TIMEOUT,
            max_size=None,
        )
        try:
            await ws.send(json.dumps(self.config.session_update()))
            while True:
                raw = await ws.recv()
                if isinstance(raw, bytes):
                    continue
                event = self._parse(raw)
                kind = event.get("type")
                if kind == "session.created":
                    session = event.get("session") or {}
                    rate = session.get("sample_rate")
                    if rate and int(rate) != self.config.sample_rate:
                        raise ShisaTTSError(
                            f"Shisa session uses {rate} Hz but "
                            f"{self.config.sample_rate} Hz was configured",
                            fatal=True,
                            code="sample_rate_mismatch",
                        )
                    return ws, session
                if kind in ("tts.error", "router.error", "error"):
                    raise self._vendor_error(event)
        except BaseException:
            ws.transport.abort()
            raise

    async def _watch(self, ws: ClientConnection) -> None:
        """Report a closed session and bring up a replacement."""
        try:
            await ws.wait_closed()
        except Exception:  # pylint: disable=broad-exception-caught
            pass
        if self._ws is ws:
            self._ws = None
        if self._stopped or self._ws is not None:
            return
        await self._notify(
            "disconnected", ws.close_code or 0, ws.close_reason or "closed"
        )
        self._schedule_reconnect()

    def _schedule_reconnect(self) -> None:
        if self._stopped or self._fatal is not None:
            return
        if self._reconnect_task is not None and not self._reconnect_task.done():
            return
        self._reconnect_task = asyncio.create_task(self._reconnect_loop())

    async def _reconnect_loop(self) -> None:
        delay = RECONNECT_BASE_DELAY
        while not self._stopped and not _usable(self._ws):
            try:
                await self._connect()
                return
            except ShisaTTSError as error:
                if error.fatal:
                    self.ten_env.log_error(
                        f"Shisa TTS reconnect stopped: {error.message}",
                        category=LOG_CATEGORY_VENDOR,
                    )
                    return
                self.ten_env.log_warn(
                    f"Shisa TTS reconnect failed, retrying in {delay}s: "
                    f"{error.message}",
                    category=LOG_CATEGORY_VENDOR,
                )
            await asyncio.sleep(delay)
            delay = min(delay * 2, RECONNECT_MAX_DELAY)

    async def _discard(self, ws: ClientConnection | None) -> None:
        """Close ``ws``; clear the current socket only if it is that one."""
        if ws is None:
            return
        if self._ws is ws:
            self._ws = None
        await self._close_quietly(ws)

    @staticmethod
    async def _close_quietly(ws: ClientConnection) -> None:
        try:
            await ws.close()
        except Exception:  # pylint: disable=broad-exception-caught
            pass

    def _spawn(self, coro) -> None:
        task = asyncio.create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _notify(
        self, status: str, code: int = 0, message: str = ""
    ) -> None:
        if self._on_status is None:
            return
        try:
            await self._on_status(status, code, message)
        except Exception as error:  # pylint: disable=broad-exception-caught
            self.ten_env.log_warn(f"Shisa TTS status callback failed: {error}")
