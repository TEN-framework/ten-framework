#
# This file is part of TEN Framework, an open source project.
# Licensed under the Apache License, Version 2.0.
# See the LICENSE file for more information.
#
"""Client for Aniwaffle's streaming endpoint, `WSS /v1/tts/stream`.

One WebSocket connection carries one request, so `AniwaffleTTSClient` opens
the next connection as soon as one is used up. Its single loop connects,
speaks one `Utterance`, retries and reports the status.
"""

import asyncio
import base64
import json
import logging
import random
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
from typing import Any

import websockets
from websockets.asyncio.client import ClientConnection
from websockets.exceptions import ConnectionClosed, InvalidStatus
from websockets.protocol import State

from .text import text_length

CONNECT_TIMEOUT_SEC = 10.0
SEND_TIMEOUT_SEC = 10.0
# Longest wait for audio, or for the end of a finished request.
PROGRESS_TIMEOUT_SEC = 30.0
MAX_ATTEMPTS = 4
# A rate limit that does not say how long needs at least 5 seconds.
MAX_BACKOFF_SEC = 6.0
# An unused connection that closes sooner than this counts as a failure.
STABLE_CONNECTION_SEC = 5.0

MAX_MESSAGE_BYTES = 4 * 1024 * 1024
MAX_ERROR_BYTES = 64 * 1024
MAX_ERROR_CHARS = 300
# At most 16 * 32 KiB of audio waits for TEN. A chunk is whole stereo frames.
CHUNK_BYTES = 32 * 1024
MAX_CHUNKS = 16

# The API's codes for a refusal that another attempt cannot change.
PERMANENT_CODES = frozenset(
    "unauthorized invalid_api_key api_key_disabled api_key_required forbidden "
    "insufficient_credit organization_suspended capability_disabled "
    "invalid_voice unsupported_output_format".split()
)
# An unknown model is a plain `invalid_request`, as is a line with a bad tag.
# Any other detail of that code can quote the text.
UNKNOWN_MODEL = "Use a model id from GET /v1/models"

# The library logs the request headers, with the key, at debug level.
_LOGGER = logging.getLogger("aniwaffle_tts_python.websockets")
_LOGGER.setLevel(logging.INFO)


@dataclass(eq=False)
class AniwaffleTTSError(Exception):
    """A failed request or connection, with text that is safe to show."""

    code: str
    message: str
    retryable: bool = False
    retry_after_sec: float = 0.0
    request_id: str = ""
    # Another attempt cannot help, or the last one failed.
    fatal: bool = False


@dataclass(frozen=True)
class AudioChunk:
    """Whole frames of signed 16-bit little-endian PCM."""

    pcm: bytes
    channels: int
    received_at: float


class Utterance:
    """Text for one Aniwaffle request. Iterate it for the audio."""

    def __init__(self) -> None:
        self.texts: list[str] = []
        self.length = 0
        self.finished = False
        self.changed = asyncio.Event()
        self.first_text_at: float | None = None
        # Text was sent, and nothing says that no audio was made of it.
        self.may_be_charged = False
        # Set while audio, or the end of the request, is due.
        self.deadline: float | None = None
        self.aborted = False
        self.error: AniwaffleTTSError | None = None
        # Full when TEN is slower than Aniwaffle; the vendor then waits.
        self.chunks: asyncio.Queue[AudioChunk | None] = asyncio.Queue(
            MAX_CHUNKS
        )

    def add_text(self, text: str) -> None:
        self.texts.append(text)
        self.length += text_length(text)
        self.changed.set()

    def finish(self) -> None:
        """No more text follows."""
        self.finished = True
        self.changed.set()

    def abort(self, error: AniwaffleTTSError | None = None) -> None:
        """End at once and drop the audio that was not read yet."""
        self.aborted = True
        self.error = error
        while not self.chunks.empty():
            self.chunks.get_nowait()
        self.chunks.put_nowait(None)

    async def __aiter__(self) -> AsyncIterator[AudioChunk]:
        while chunk := await self.chunks.get():
            if self.aborted:
                return
            yield chunk


def backoff_delay(attempt: int, retry_after_sec: float) -> float:
    delay = min(MAX_BACKOFF_SEC, 0.5 * 2 ** (attempt - 1))
    return max(delay * random.uniform(0.75, 1), retry_after_sec)


class AniwaffleTTSClient:
    def __init__(
        self,
        *,
        url: str,
        headers: dict[str, str],
        request: dict[str, Any],
        on_status: Callable[..., Awaitable[None]],
    ) -> None:
        self._url = url
        self._headers = headers
        self._request = request
        # Called with "connecting", "connected", "disconnected" or "failed".
        self._on_status = on_status
        # Set by a fatal refusal. Later requests fail with it at once.
        self._failure: AniwaffleTTSError | None = None
        self._failures = 0
        self._utterance: Utterance | None = None
        self._submitted = asyncio.Event()
        # The connection that carries `_speaking`.
        self._websocket: ClientConnection | None = None
        self._speaking: Utterance | None = None
        self._task: asyncio.Task[None] | None = None
        self.closing = False

    def start(self) -> None:
        """Open a connection before the first text arrives."""
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._run())

    def submit(self, utterance: Utterance) -> None:
        """Speak an utterance. The previous one must have ended."""
        if self.closing or self._failure is not None:
            utterance.abort(
                self._failure
                or AniwaffleTTSError("closed", "The extension has stopped")
            )
            return
        self._utterance = utterance
        self._failures = 0
        self._submitted.set()
        self.start()

    def cancel(self, utterance: Utterance) -> None:
        """Stop generation. Aniwaffle stops when the connection closes."""
        utterance.abort()
        self._release(utterance)
        if self._speaking is utterance and self._websocket is not None:
            self._websocket.transport.abort()

    async def close(self) -> None:
        self.closing = True
        if self._task is not None:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)

    def _release(self, utterance: Utterance) -> None:
        if self._utterance is utterance:
            self._utterance = None
            self._submitted.clear()

    async def _run(self) -> None:
        error = None
        try:
            while not self.closing and self._failure is None:
                await self._use_one_connection()
        except Exception as exc:  # the next submit() starts over
            error = self._normalize(exc)
        finally:
            # However this ends, nobody may keep waiting for it.
            if self._utterance is not None:
                self._utterance.abort(error or self._failure)
                self._release(self._utterance)

    async def _use_one_connection(self) -> None:
        """Open a connection, speak one utterance and settle the outcome."""
        error: AniwaffleTTSError | None = None
        await self._on_status("connecting")
        started_at = time.monotonic()
        try:
            self._websocket = websocket = await self._connect()
            opened_at = time.monotonic()
            await self._on_status("connected", seconds=opened_at - started_at)
            await self._wait_for_utterance(websocket)
            if websocket.state is State.OPEN:
                self._speaking = self._utterance
                await self._exchange(websocket, self._speaking)
            elif time.monotonic() - opened_at < STABLE_CONNECTION_SEC:
                raise _closed(websocket.close_code)
        except Exception as exc:
            error = self._normalize(exc)
        finally:
            # A closing handshake would wait for generation to stop.
            if self._websocket is not None:
                self._websocket.transport.abort()
            utterance, self._speaking = self._speaking, None
            self._websocket = None

        if error is not None and utterance is None:
            utterance = self._utterance
        if utterance is not None and utterance.aborted:
            error = utterance = None
        retry = False
        if error is not None:
            self._failures += 1
            if error.fatal:
                self._failure = error
            if error.retryable and utterance and utterance.may_be_charged:
                # Sending the text again could charge it twice.
                error.retryable = False
                error.message += " Part of the text may be charged."
            if error.retryable:
                error.fatal = self._failures >= MAX_ATTEMPTS
                short = error.retry_after_sec <= MAX_BACKOFF_SEC
                retry = short and not error.fatal
        await self._on_status("disconnected", error=error)
        if error is not None and retry:
            delay = backoff_delay(self._failures, error.retry_after_sec)
            await asyncio.sleep(delay)
            return
        self._failures = 0
        if utterance is not None:
            utterance.error = error
            await utterance.chunks.put(None)
            self._release(utterance)
        elif error is not None:
            await self._on_status("failed", error=error)
        if error is not None and self._failure is None:
            if utterance is None or error.fatal or error.retry_after_sec:
                # Do not keep knocking while nobody needs a connection.
                await self._submitted.wait()

    async def _connect(self) -> ClientConnection:
        connecting = websockets.connect(
            self._url,
            additional_headers=self._headers,
            logger=_LOGGER,
            open_timeout=CONNECT_TIMEOUT_SEC,
            max_size=MAX_MESSAGE_BYTES,
            max_queue=4,
        )
        # A redirect could take the key to another address.
        connecting.process_redirect = lambda exc: exc
        return await connecting

    async def _wait_for_utterance(self, websocket: ClientConnection) -> None:
        """Return when there is one, or when the connection is closed."""
        while self._utterance is None and websocket.state is State.OPEN:
            waits = {
                asyncio.create_task(websocket.wait_closed()),
                asyncio.create_task(self._submitted.wait()),
            }
            try:
                await asyncio.wait(waits, return_when=asyncio.FIRST_COMPLETED)
            finally:
                for wait in waits:
                    wait.cancel()

    async def _exchange(
        self, websocket: ClientConnection, utterance: Utterance
    ) -> None:
        utterance.deadline = None
        sender = asyncio.create_task(self._send(websocket, utterance))
        receiver = asyncio.create_task(self._receive(websocket, utterance))
        try:
            await asyncio.wait(
                {sender, receiver}, return_when=asyncio.FIRST_EXCEPTION
            )
            # When sending failed, the reason may still be on its way.
            await asyncio.wait({receiver}, timeout=1)
            for task in (receiver, sender):
                if task.done():
                    task.result()
        finally:
            sender.cancel()
            receiver.cancel()
            await asyncio.gather(sender, receiver, return_exceptions=True)

    async def _send(
        self, websocket: ClientConnection, utterance: Utterance
    ) -> None:
        """Send text as it arrives, flushing each piece for low latency."""

        async def send(**event: Any) -> None:
            await asyncio.wait_for(
                websocket.send(json.dumps(event)), SEND_TIMEOUT_SEC
            )

        await send(event="start", request=self._request)
        sent = 0
        while True:
            while sent < len(utterance.texts):
                utterance.deadline = time.monotonic() + PROGRESS_TIMEOUT_SEC
                if utterance.first_text_at is None:
                    utterance.first_text_at = time.monotonic()
                utterance.may_be_charged = True
                await send(event="text", text=utterance.texts[sent])
                await send(event="flush")
                sent += 1
            if utterance.finished:
                utterance.deadline = time.monotonic() + PROGRESS_TIMEOUT_SEC
                await send(event="stop")
                return
            utterance.changed.clear()
            await utterance.changed.wait()

    async def _receive(
        self, websocket: ClientConnection, utterance: Utterance
    ) -> None:
        """Queue the audio until the request finishes."""
        carry = b""
        channels = None
        while True:
            try:
                raw = await asyncio.wait_for(websocket.recv(), 1)
                received_at = time.monotonic()
            except asyncio.TimeoutError:
                raw = None
            # Checked for every message, so only audio extends the wait.
            if utterance.deadline and time.monotonic() > utterance.deadline:
                raise TimeoutError
            if raw is None:
                continue
            event = _decode(raw)
            kind = event.get("event")
            if kind != "audio" and len(raw) > MAX_ERROR_BYTES:
                raise _unexpected("an oversized message")
            if kind == "error":
                error = self._reported_error(event)
                if error.code == "rate_limited" and channels is None:
                    utterance.may_be_charged = False
                raise error
            if kind == "finish":
                if carry or not utterance.finished:
                    raise _unexpected("an incomplete response")
                return
            if kind != "audio":
                continue  # such as usage

            # An event may end inside a frame; keep the rest for the next one.
            pcm = carry + _decode_audio(event, self._request["output_format"])
            channels = channels or event.get("channels", 1)
            if event.get("channels", 1) != channels or channels not in (1, 2):
                raise _unexpected("audio with the wrong channels")
            whole = len(pcm) - len(pcm) % (2 * channels)
            pcm, carry = pcm[:whole], pcm[whole:]
            for start in range(0, whole, CHUNK_BYTES):
                part = pcm[start : start + CHUNK_BYTES]
                chunk = AudioChunk(part, channels, received_at)
                # Nobody makes room in the queue after an abort.
                if not utterance.aborted:
                    await utterance.chunks.put(chunk)
            if whole:
                # Whether more is due is unknown until the text has ended.
                utterance.deadline = None
                if utterance.finished:
                    utterance.deadline = time.monotonic() + PROGRESS_TIMEOUT_SEC

    def _normalize(self, exc: Exception) -> AniwaffleTTSError:
        """Library errors can quote the address and headers; do not."""
        if isinstance(exc, AniwaffleTTSError):
            return exc
        if isinstance(exc, InvalidStatus):
            return self._refusal(exc)
        if isinstance(exc, ConnectionClosed):
            return _closed(exc.rcvd.code if exc.rcvd is not None else None)
        if isinstance(exc, (asyncio.TimeoutError, TimeoutError)):
            return AniwaffleTTSError(
                "timeout", "Aniwaffle did not respond in time.", retryable=True
            )
        return AniwaffleTTSError(
            "connection_failed",
            f"The connection to Aniwaffle failed ({type(exc).__name__}).",
            retryable=True,
        )

    def _refusal(self, exc: InvalidStatus) -> AniwaffleTTSError:
        """The answer to the handshake, with the API's reason if it is one."""
        response = exc.response
        event: dict[str, Any] = {}
        if len(response.body or b"") <= MAX_ERROR_BYTES:
            try:
                event = _decode(response.body)
            except AniwaffleTTSError:
                pass
        if event.get("event") != "error":
            event = {}
        event.setdefault("retry_after_s", response.headers.get("Retry-After"))
        return self._reported_error(event, response.status_code)

    def _reported_error(
        self, event: dict[str, Any], status: int = 0
    ) -> AniwaffleTTSError:
        code = self._clean(event.get("code")) or (
            f"http_{status}" if status else "provider_error"
        )
        detail = self._clean(event.get("detail")) or f"Aniwaffle error {code}."
        request_id = self._clean(event.get("request_id"))
        unknown_model = UNKNOWN_MODEL in detail
        if unknown_model:
            detail = UNKNOWN_MODEL
        elif code == "invalid_request":
            reference = f"{code}, {request_id}" if request_id else code
            detail = f"Aniwaffle refused the text ({reference})."
        # A refused handshake is final, except for a limit or an outage.
        busy = status == 429 or status >= 500
        fatal = unknown_model or code in PERMANENT_CODES
        fatal = fatal or (status > 0 and not busy)
        try:
            wait = float(event.get("retry_after_s") or 0)
        except (TypeError, ValueError):
            wait = 0.0
        if wait <= 0 and (code == "rate_limited" or status == 429):
            wait = random.uniform(5, MAX_BACKOFF_SEC)
        return AniwaffleTTSError(
            code,
            f"HTTP {status}: {detail}" if status else detail,
            retryable=not fatal and event.get("retryable", busy) is True,
            retry_after_sec=max(wait, 0.0),
            fatal=fatal,
            request_id=request_id,
        )

    def _clean(self, value: Any) -> str:
        """Take the key and control characters out of a text and cut it."""
        text = "".join(c for c in str(value or "") if c.isprintable())
        key = self._headers["Authorization"].removeprefix("Bearer ")
        return text.replace(key, "***")[:MAX_ERROR_CHARS]


def _closed(code: int | None) -> AniwaffleTTSError:
    return AniwaffleTTSError(
        "connection_closed",
        f"Aniwaffle closed the connection early (code {code or 'none'}).",
        retryable=True,
    )


def _unexpected(what: str) -> AniwaffleTTSError:
    return AniwaffleTTSError("unexpected_message", f"Aniwaffle sent {what}")


def _decode(raw: Any) -> dict[str, Any]:
    try:
        event = json.loads(raw)
    except (TypeError, ValueError, RecursionError):
        event = None
    if not isinstance(event, dict):
        raise _unexpected("an unreadable message")
    return event


def _decode_audio(event: dict[str, Any], expected: str) -> bytes:
    if event.get("format") != expected:
        raise _unexpected(f"audio that is not {expected}")
    try:
        return base64.b64decode(event["audio"], validate=True)
    except (KeyError, TypeError, ValueError):
        raise _unexpected("unreadable audio") from None
