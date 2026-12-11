#
# This file is part of TEN Framework, an open source project.
# Licensed under the Apache License, Version 2.0.
# See the LICENSE file for more information.
#
"""Blaze realtime text-to-speech over one long-lived WebSocket.

The socket opens at start and serves request after request: text is
appended as it arrives, `text_input_end` flushes, and `speech.done` ends the
request. Blaze has no cancel event, so a flush that interrupts a request
with text in flight closes the socket and opens a fresh one.
"""

from __future__ import annotations

import asyncio
import json
import os
import time
from collections import OrderedDict
from collections.abc import Coroutine
from dataclasses import dataclass
from typing import Any

from pydantic import ValidationError
from ten_ai_base.const import LOG_CATEGORY_KEY_POINT, LOG_CATEGORY_VENDOR
from ten_ai_base.helper import PCMWriter
from ten_ai_base.message import (
    ModuleError,
    ModuleErrorCode,
    ModuleErrorVendorInfo,
    ModuleType,
    TTSAudioEndReason,
)
from ten_ai_base.struct import TTSTextInput
from ten_ai_base.tts2 import AsyncTTS2BaseExtension
from ten_runtime import AsyncTenEnv

from .blaze_tts import BlazeTTSClient, BlazeTTSError, vendor_error
from .config import DEFAULT_SAMPLE_RATE, BlazeTTSConfig

VENDOR = "blaze"
# How long a request waits for a connection before it fails.
CONNECT_WAIT_S = 15.0
RECONNECT_MAX_DELAY_S = 8.0
# Request ids remembered after they end, to release late chunks.
ENDED_MEMORY = 64
FATAL_KINDS = frozenset(
    {
        "authentication_error",
        "permission_error",
        "insufficient_credits_error",
    }
)
FATAL_HTTP = frozenset({"400", "401", "402", "403", "404"})


def _describe(e: Exception) -> str:
    """A config error that names the fields at fault but never their values."""
    if isinstance(e, ValidationError):
        return "; ".join(
            f"{'.'.join(map(str, x['loc']))}: {x['msg']}"
            for x in e.errors(include_input=False, include_url=False)
        )
    return str(e)


@dataclass
class _Request:
    request_id: str
    # Whitespace held back until text follows it.
    carry: str = ""
    # The connection this request's text went to.
    client: BlazeTTSClient | None = None
    first_send_at: float | None = None
    audio_start_at: float | None = None
    audio_bytes: int = 0
    flushed: bool = False
    done: bool = False
    timer: asyncio.Task[None] | None = None


class BlazeTTSExtension(AsyncTTS2BaseExtension):
    def __init__(self, name: str) -> None:
        super().__init__(name)
        self.config: BlazeTTSConfig | None = None
        self._client: BlazeTTSClient | None = None
        self._ready = asyncio.Event()
        self._fatal: ModuleError | None = None
        self._stopped = False
        self._attempts = 0
        self._connect_task: asyncio.Task[None] | None = None
        self._closing: set[asyncio.Task[None]] = set()
        self._req: _Request | None = None
        self._ended: OrderedDict[str, TTSAudioEndReason] = OrderedDict()
        self._recorders: dict[str, PCMWriter] = {}

    # ---------- lifecycle ----------

    async def on_init(self, ten_env: AsyncTenEnv) -> None:
        await super().on_init(ten_env)
        config_json: str | None = None
        try:
            config_json, error = await ten_env.get_property_to_json("")
            if error:
                raise ValueError(f"cannot read properties: {error}")
            config = BlazeTTSConfig.model_validate_json(config_json or "{}")
            config.update_params()
        except Exception as e:  # pylint: disable=broad-exception-caught
            message = self._clean(_describe(e), _raw_key(config_json))
            ten_env.log_error(
                f"invalid Blaze config: {message}",
                category=LOG_CATEGORY_KEY_POINT,
            )
            await self.send_tts_error(
                request_id="",
                error=self._error(message, "invalid_config", fatal=True),
            )
            return
        self.config = config
        ten_env.log_info(
            f"config: {config.safe_summary()}",
            category=LOG_CATEGORY_KEY_POINT,
        )

    async def on_start(self, ten_env: AsyncTenEnv) -> None:
        await super().on_start(ten_env)
        if self.config is not None:
            self._schedule_connect()

    async def on_stop(self, ten_env: AsyncTenEnv) -> None:
        # An exception escaping on_stop aborts TEN, so nothing here raises.
        self._stopped = True
        self._ready.set()
        task, self._connect_task = self._connect_task, None
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        if self._req is not None and self._req.timer is not None:
            self._req.timer.cancel()
        client, self._client = self._client, None
        if client is not None:
            try:
                await client.close()
            except Exception as e:  # pylint: disable=broad-exception-caught
                ten_env.log_warn(f"Blaze close on stop: {type(e).__name__}")
        await asyncio.gather(*self._closing, return_exceptions=True)
        for request_id in list(self._recorders):
            await self._flush_recorder(request_id)
        await super().on_stop(ten_env)

    def vendor(self) -> str:
        return VENDOR

    def vendor_metadata(self) -> dict[str, Any]:
        if self.config is None:
            return {}
        return {
            "model": self.config.model,
            "voice": self.config.voice,
            "language": self.config.language,
            "url": self.config.url,
        }

    def synthesize_audio_sample_rate(self) -> int:
        return self.config.sample_rate if self.config else DEFAULT_SAMPLE_RATE

    # ---------- errors ----------

    def _clean(self, text: str, key: str = "") -> str:
        """Remove the API key from a message."""
        key = key or (self.config.api_key if self.config else "")
        if len(key) >= 4:
            text = text.replace(key, "***")
        return text

    def _error(
        self,
        message: str,
        code: str,
        *,
        fatal: bool,
        vendor_message: str | None = None,
    ) -> ModuleError:
        return ModuleError(
            module=ModuleType.TTS,
            code=(
                ModuleErrorCode.FATAL_ERROR.value
                if fatal
                else ModuleErrorCode.NON_FATAL_ERROR.value
            ),
            message=message,
            vendor_info=ModuleErrorVendorInfo(
                vendor=VENDOR,
                code=code,
                message=message if vendor_message is None else vendor_message,
            ),
        )

    def _vendor_error(
        self, e: BlazeTTSError, *, connecting: bool
    ) -> tuple[ModuleError, bool]:
        """The module error for a Blaze error, and whether it is fatal."""
        fatal = (
            e.kind in FATAL_KINDS
            or (e.kind == "http_error" and e.code in FATAL_HTTP)
            # The session itself was refused: a bad model, language or
            # voice fails the same way on every retry.
            or (connecting and e.kind == "invalid_request_error")
        )
        message = self._clean(e.message)
        text = f"{e.kind}: {message}" if e.kind else message
        return (
            self._error(text, e.code, fatal=fatal, vendor_message=message),
            fatal,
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

    def _schedule_connect(self) -> None:
        if self._stopped or self._fatal is not None:
            return
        if self._connect_task is not None and not self._connect_task.done():
            return
        self._connect_task = self._spawn(self._connect_loop())

    async def _connect_loop(self) -> None:
        assert self.config is not None
        base_s = max(0, self.config.reconnect_delay_ms) / 1000
        while not self._stopped and self._fatal is None:
            await self.on_connecting()
            started = time.monotonic()
            client = self._new_client()
            try:
                await client.open()
            except BlazeTTSError as e:
                error, fatal = self._vendor_error(e, connecting=True)
                await self._connect_failed(error, fatal)
                if fatal:
                    return
            except Exception as e:  # pylint: disable=broad-exception-caught
                message = self._clean(
                    f"connect failed: {type(e).__name__}: {e}"
                )
                await self._connect_failed(
                    self._error(message, "connect_failed", fatal=False), False
                )
            else:
                if self._stopped:
                    await client.close()
                    return
                self._client = client
                self._attempts = 0
                await self.on_connected()
                await self.metrics_connect_delay(
                    int((time.monotonic() - started) * 1000),
                    request_id=self._active_id(),
                )
                self.ten_env.log_info(
                    "vendor_status_changed: session.created",
                    category=LOG_CATEGORY_VENDOR,
                )
                self._ready.set()
                return
            self._attempts += 1
            await asyncio.sleep(
                # Bounded exponent: a long outage must not overflow the float.
                min(
                    base_s * 2 ** min(self._attempts - 1, 16),
                    RECONNECT_MAX_DELAY_S,
                )
            )

    def _new_client(self) -> BlazeTTSClient:
        assert self.config is not None
        client: BlazeTTSClient

        async def on_event(message: dict[str, Any]) -> None:
            await self._on_event(client, message)

        async def on_audio(data: bytes, arrived: float) -> None:
            await self._on_audio(client, data, arrived)

        async def on_closed(code: int | None, reason: str, clean: bool) -> None:
            await self._on_closed(client, code, reason, clean)

        client = BlazeTTSClient(self.config, on_event, on_audio, on_closed)
        return client

    async def _connect_failed(self, error: ModuleError, fatal: bool) -> None:
        self.ten_env.log_error(
            f"vendor_error: connect failed: {error.message}",
            category=LOG_CATEGORY_VENDOR,
        )
        await self.on_disconnected(
            code=error.code,
            message=error.message,
            vendor_info=error.vendor_info,
        )
        if fatal:
            self._fatal = error
            self._ready.set()  # wake waiting requests: they fail now
        await self.send_tts_error(self._active_id(), error)

    def _active_id(self) -> str:
        req = self._req
        return req.request_id if req is not None and not req.done else ""

    async def _wait_ready(self) -> BlazeTTSClient:
        deadline = time.monotonic() + CONNECT_WAIT_S
        while True:
            if self._fatal is not None:
                raise _Fatal(self._fatal)
            client = self._client
            if client is not None and client.is_open():
                return client
            if self._stopped:
                raise asyncio.CancelledError()
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("no Blaze connection")
            self._schedule_connect()
            try:
                await asyncio.wait_for(self._ready.wait(), remaining)
            except asyncio.TimeoutError:
                pass

    def _restart(self, client: BlazeTTSClient | None, why: str) -> None:
        """Abandon a socket with synthesis queued on it, and open another."""
        if client is None or client is not self._client:
            return
        self._client = None
        self._ready.clear()
        self.ten_env.log_info(
            f"vendor_status_changed: reconnecting after {why}",
            category=LOG_CATEGORY_VENDOR,
        )
        task = self._spawn(self._abandon(client, why))
        self._closing.add(task)
        task.add_done_callback(self._closing.discard)

    async def _abandon(self, client: BlazeTTSClient, why: str) -> None:
        await self.on_disconnected(code=0, message=why)
        await client.close()
        self._schedule_connect()

    async def _on_closed(
        self,
        client: BlazeTTSClient,
        code: int | None,
        reason: str,
        clean: bool,
    ) -> None:
        if client is not self._client:
            return  # already replaced
        self._client = None
        self._ready.clear()
        if self._stopped:
            return
        message = self._clean(reason or "closed")
        self.ten_env.log_warn(
            f"vendor_status_changed: closed {code} {message}",
            category=LOG_CATEGORY_VENDOR,
        )
        await self.on_disconnected(code=code or 0, message=message)
        req = self._req
        if req is not None and not req.done and req.client is client:
            await self._end(
                req,
                TTSAudioEndReason.ERROR,
                self._error(
                    f"connection closed: {code} {message}",
                    str(code or 1006),
                    fatal=False,
                ),
            )
        elif not clean and self._fatal is None:
            await self.send_tts_error(
                "",
                self._error(
                    f"connection closed: {code} {message}",
                    str(code or 1006),
                    fatal=False,
                ),
            )
        self._schedule_connect()

    # ---------- requests ----------

    async def request_tts(self, t: TTSTextInput) -> None:
        if self.config is None or self._stopped:
            if t.text_input_end:
                # The config error went out at init; release the queue.
                await self.finish_request(
                    t.request_id, reason=TTSAudioEndReason.ERROR
                )
            return
        reason = self._ended.get(t.request_id)
        if reason is not None:
            # The base reopened an ended request for a late chunk; end it
            # again or every later request waits behind it.
            await self.finish_request(t.request_id, reason=reason)
            return
        req = self._req
        if req is None or req.request_id != t.request_id:
            req = await self._begin(t.request_id)
        text = req.carry + t.text
        if text.strip():
            req.carry = ""
            if not await self._append(req, text):
                return
        else:
            req.carry = text
        if t.text_input_end and not req.done:
            if req.client is None:
                # Nothing to speak: whitespace only, or no text at all.
                await self._end(req, TTSAudioEndReason.REQUEST_END)
                return
            req.flushed = True
            if await req.client.flush():
                self._arm_timer(req)
            # else: the close handler ends the request

    async def _begin(self, request_id: str) -> _Request:
        previous = self._req
        if previous is not None and previous.timer is not None:
            previous.timer.cancel()
        req = _Request(request_id)
        self._req = req
        # An odd tail of the previous request is not this request's audio.
        self.leftover_bytes = b""
        self.metrics_reset()
        if self.config is not None and self.config.dump:
            os.makedirs(self.config.dump_path, exist_ok=True)
            self._recorders[request_id] = PCMWriter(
                os.path.join(
                    self.config.dump_path, f"blaze_tts_{request_id}.pcm"
                )
            )
        return req

    async def _append(self, req: _Request, text: str) -> bool:
        try:
            client = await self._wait_ready()
        except _Fatal:
            # The fatal error was reported once, when it happened.
            await self._end(req, TTSAudioEndReason.ERROR)
            return False
        except TimeoutError as e:
            await self._end(
                req,
                TTSAudioEndReason.ERROR,
                self._error(str(e), "connect_timeout", fatal=False),
            )
            return False
        if req is not self._req or req.done:
            return False  # interrupted while waiting
        if req.client is not None and req.client is not client:
            return False  # its connection is gone; the close ended it
        req.client = client
        if req.first_send_at is None:
            # TTFB runs from the first text Blaze receives.
            req.first_send_at = time.monotonic()
        self.metrics_add_output_characters(len(text))
        return await client.append(text)

    def _arm_timer(self, req: _Request) -> None:
        """(Re)start the wait for Blaze's next event on a flushed request."""
        if req.timer is not None:
            req.timer.cancel()
        req.timer = self._spawn(self._timeout(req))

    async def _timeout(self, req: _Request) -> None:
        assert self.config is not None
        await asyncio.sleep(self.config.response_timeout_ms / 1000)
        if req.done:
            return
        client = req.client
        await self._end(
            req,
            TTSAudioEndReason.ERROR,
            self._error(
                f"no speech.done within {self.config.response_timeout_ms} ms",
                "response_timeout",
                fatal=False,
            ),
        )
        self._restart(client, "response timeout")

    async def cancel_tts(self) -> None:
        req = self._req
        if req is None or req.done:
            return
        client = req.client
        await self._end(req, TTSAudioEndReason.INTERRUPTED)
        # Blaze would still speak text already sent; only a new socket
        # drops it.
        self._restart(client, "interrupted")

    async def _end(
        self,
        req: _Request,
        reason: TTSAudioEndReason,
        error: ModuleError | None = None,
    ) -> None:
        """Emit the one audio end of a request and release it."""
        if req.done:
            return
        req.done = True
        if req.timer is not None and req.timer is not asyncio.current_task():
            req.timer.cancel()
        self._ended[req.request_id] = reason
        while len(self._ended) > ENDED_MEMORY:
            self._ended.popitem(last=False)
        if error is not None:
            await self.send_tts_error(req.request_id, error)
        if req.audio_start_at is None:
            await self.send_tts_audio_start(req.request_id)
            req.audio_start_at = time.monotonic()
        await self.send_tts_audio_end(
            request_id=req.request_id,
            request_event_interval_ms=int(
                (time.monotonic() - req.audio_start_at) * 1000
            ),
            request_total_audio_duration_ms=self._duration_ms(req.audio_bytes),
            reason=reason,
        )
        await self._flush_recorder(req.request_id)
        if reason == TTSAudioEndReason.INTERRUPTED:
            return  # the base finishes an interrupted request itself
        await self.send_usage_metrics(req.request_id)
        await self.finish_request(req.request_id, reason=reason)

    def _duration_ms(self, audio_bytes: int) -> int:
        per_second = (
            self.synthesize_audio_sample_rate()
            * self.synthesize_audio_channels()
            * self.synthesize_audio_sample_width()
        )
        return int(audio_bytes * 1000 / per_second)

    # ---------- Blaze events ----------

    async def _on_audio(
        self, client: BlazeTTSClient, data: bytes, arrived: float
    ) -> None:
        req = self._req
        if (
            client is not self._client
            or req is None
            or req.done
            or req.client is not client
        ):
            return  # audio of an interrupted or finished request
        if req.audio_start_at is None:
            await self.send_tts_audio_start(req.request_id)
            req.audio_start_at = time.monotonic()
            assert req.first_send_at is not None
            await self.send_tts_ttfb_metrics(
                request_id=req.request_id,
                ttfb_ms=int((arrived - req.first_send_at) * 1000),
            )
            if req.done or self._req is not req:
                return  # flushed while the start was being sent
        self.metrics_add_recv_audio_chunks(data)
        # The base sends whole samples and keeps an odd tail for the next
        # chunk; count and dump only what left as frames.
        combined = self.leftover_bytes + data
        await self.send_tts_audio_data(data)
        emitted = combined[: len(combined) - len(self.leftover_bytes)]
        req.audio_bytes += len(emitted)
        recorder = self._recorders.get(req.request_id)
        if recorder is not None and emitted:
            await recorder.write(emitted)
        if req.flushed:
            self._arm_timer(req)

    async def _on_event(
        self, client: BlazeTTSClient, message: dict[str, Any]
    ) -> None:
        if client is not self._client:
            return
        kind = message.get("type")
        req = self._req
        mine = req is not None and not req.done and req.client is client
        if kind == "speech.done":
            if mine and req is not None and req.flushed:
                await self._end(req, TTSAudioEndReason.REQUEST_END)
        elif kind == "error":
            await self._on_vendor_error(client, message, req if mine else None)
        elif kind == "speech.audio.started":
            rate = message.get("sample_rate")
            if rate is not None and rate != self.synthesize_audio_sample_rate():
                self.ten_env.log_warn(
                    f"vendor_message: Blaze sends {rate} Hz, "
                    f"expected {self.synthesize_audio_sample_rate()} Hz",
                    category=LOG_CATEGORY_VENDOR,
                )
        else:
            self.ten_env.log_debug(
                f"vendor_message: type={kind}", category=LOG_CATEGORY_VENDOR
            )

    async def _on_vendor_error(
        self,
        client: BlazeTTSClient,
        message: dict[str, Any],
        req: _Request | None,
    ) -> None:
        error, fatal = self._vendor_error(
            vendor_error(message), connecting=False
        )
        self.ten_env.log_error(
            f"vendor_error: {error.message}", category=LOG_CATEGORY_VENDOR
        )
        if fatal:
            self._fatal = error
            self._ready.set()
        if req is not None:
            await self._end(req, TTSAudioEndReason.ERROR, error)
        else:
            await self.send_tts_error("", error)
        # The failed text may still be queued for synthesis: start over.
        self._restart(client, "vendor error")

    async def _flush_recorder(self, request_id: str) -> None:
        recorder = self._recorders.pop(request_id, None)
        if recorder is None:
            return
        try:
            await recorder.flush()
        except Exception as e:  # pylint: disable=broad-exception-caught
            self.ten_env.log_warn(f"dump flush failed: {type(e).__name__}")


class _Fatal(Exception):
    def __init__(self, error: ModuleError) -> None:
        super().__init__(error.message)
        self.error = error


def _raw_key(config_json: str | None) -> str:
    """The API key from raw properties, for redacting config errors."""
    try:
        params = json.loads(config_json or "{}").get("params") or {}
        key = params.get("api_key")
    except (ValueError, AttributeError):
        return ""
    return key.strip() if isinstance(key, str) else ""
