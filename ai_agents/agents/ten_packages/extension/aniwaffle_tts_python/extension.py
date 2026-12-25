#
# This file is part of TEN Framework, an open source project.
# Licensed under the Apache License, Version 2.0.
# See the LICENSE file for more information.
#
import asyncio
import os
import re
import time
import uuid
from collections import deque
from contextlib import suppress
from dataclasses import dataclass
from typing import Any

from pydantic import ValidationError
from ten_ai_base.const import LOG_CATEGORY_KEY_POINT, LOG_CATEGORY_VENDOR
from ten_ai_base.helper import write_pcm_to_file
from ten_ai_base.message import (
    ModuleError,
    ModuleErrorCode,
    ModuleErrorVendorInfo,
    ModuleType,
    TTSAudioEndReason,
)
from ten_ai_base.struct import TTSFlush, TTSTextInput
from ten_ai_base.tts2 import AsyncTTS2BaseExtension
from ten_runtime import AsyncTenEnv, Data

from .aniwaffle_tts import (
    AniwaffleTTSClient,
    AniwaffleTTSError,
    AudioChunk,
    Utterance,
)
from .config import AniwaffleTTSConfig, config_error
from .text import SpeechText, text_length

# How long a flush waits for TEN to take the audio frame being sent.
FLUSH_TIMEOUT_SEC = 2.0
# How many IDs of interrupted or failed requests are remembered.
MAX_OVER = 16


@dataclass(eq=False)
class Request:
    """State of one TEN request, from its first text to its audio end."""

    id: str
    text: SpeechText
    utterance: Utterance | None = None
    # Emits the audio of `utterance`.
    player: asyncio.Task[None] | None = None
    # Some text of this request could not be spoken.
    failed: bool = False
    audio_started_at: float | None = None
    audio_bytes: int = 0
    dump_path: str = ""
    # Set together, once the outcome is decided; no audio may follow.
    reason: TTSAudioEndReason | None = None
    ending: asyncio.Task[None] | None = None


class AniwaffleTTSExtension(AsyncTTS2BaseExtension):
    def __init__(self, name: str) -> None:
        super().__init__(name)
        self.config = AniwaffleTTSConfig()
        self.client: AniwaffleTTSClient | None = None
        self.request: Request | None = None
        # IDs whose last text has not arrived yet: is the request over, because
        # it was interrupted or has failed?
        self._unfinished: dict[str, bool] = {}
        # Failed IDs. The base may still have text of them in its queue.
        self._failed: deque[str] = deque(maxlen=MAX_OVER)
        self._stopping = False
        self._config_error: AniwaffleTTSError | None = None
        self._channels = 1

    async def on_init(self, ten_env: AsyncTenEnv) -> None:
        await super().on_init(ten_env)
        try:
            config_json, error = await ten_env.get_property_to_json("")
            if error:
                raise ValueError("The extension properties cannot be read")
            config = AniwaffleTTSConfig.model_validate_json(config_json)
            config.update_params()
            config.validate_params()
            self.config = config
            ten_env.log_info(
                f"config: {config.to_str()}", category=LOG_CATEGORY_KEY_POINT
            )
        except Exception as exc:
            self._config_error = failure = AniwaffleTTSError(
                "invalid_config",
                f"Invalid configuration: {config_error(exc)}",
                fatal=True,
            )
            await self.send_tts_error("", self._module_error(failure))

    async def on_start(self, ten_env: AsyncTenEnv) -> None:
        await super().on_start(ten_env)
        if self._config_error is None:
            self.client = AniwaffleTTSClient(
                url=self.config.url,
                headers=self.config.headers(),
                request=self.config.request(),
                on_status=self._on_status,
            )
            self.client.start()

    async def on_stop(self, ten_env: AsyncTenEnv) -> None:
        self._stopping = True
        # An exception that escapes on_stop makes TEN abort the process.
        try:
            if self.client is not None:
                self.client.closing = True  # no new connection
            await self.cancel_tts()
            if self.client is not None:
                await self.client.close()
        except Exception as exc:
            ten_env.log_warn(f"Aniwaffle TTS cleanup: {type(exc).__name__}")
        await super().on_stop(ten_env)

    def vendor(self) -> str:
        return "aniwaffle"

    def vendor_metadata(self) -> dict[str, Any]:
        # Without `key`: the base class shows a part of it.
        return {
            "url": self.config.url,
            "model": self.config.params.model,
            "voice_id": self.config.params.voice_id,
        }

    def synthesize_audio_sample_rate(self) -> int:
        return self.config.params.sample_rate

    def synthesize_audio_channels(self) -> int:
        return self._channels

    async def on_data(self, ten_env: AsyncTenEnv, data: Data) -> None:
        """Drop late text of a request that is over. This happens in the order
        of arrival, which the queue of the base does not always keep."""
        payload, _ = data.get_property_to_json("")
        with suppress(ValidationError):  # the base reports it
            if data.get_name() == "tts_flush":
                TTSFlush.model_validate_json(payload)
                self._drop_late_text(*self._unfinished)
            elif data.get_name() == "tts_text_input":
                text_input = TTSTextInput.model_validate_json(payload)
                request_id = text_input.request_id
                over = self._unfinished.pop(request_id, None)
                if over is None and request_id in self._failed:
                    self._failed.remove(request_id)  # used again
                if not text_input.text_input_end:
                    self._unfinished[request_id] = bool(over)
                if over:
                    return
        await super().on_data(ten_env, data)

    def _drop_late_text(self, *request_ids: str) -> None:
        for request_id in request_ids:
            if self._unfinished.pop(request_id, None) is not None:
                self._unfinished[request_id] = True
        over = [key for key, value in self._unfinished.items() if value]
        for request_id in over[:-MAX_OVER]:
            del self._unfinished[request_id]

    async def request_tts(self, text_input: TTSTextInput) -> None:
        # The base cancels current_task on a flush. Without a task of its own
        # the whole input loop would be blocked in the interrupted request.
        self.current_task = asyncio.create_task(self._request_tts(text_input))
        await self.current_task

    async def _request_tts(self, text_input: TTSTextInput) -> None:
        if self._stopping:
            return
        request = self.request
        request_id = text_input.request_id
        if request is not None and request.id != request_id:
            request = None
        reason = request.reason if request is not None else None
        if request_id in self._failed:
            reason = TTSAudioEndReason.ERROR
        if reason is not None:
            # The base reopened the ended request for this text. Finish it
            # again, or it would hold back every later request.
            await self.finish_request(request_id, reason=reason)
            return
        if request is None:
            limit = self.config.params.max_request_chars
            self.request = request = Request(request_id, SpeechText(limit))
            # The base may keep an incomplete frame of the previous request.
            self.leftover_bytes = b""
        if self._config_error is not None:
            await self._end(request, self._config_error)
            return

        for piece in request.text.feed(
            text_input.text, text_input.text_input_end
        ):
            await self._speak(request, piece)
            if request.reason is not None:
                return
        if text_input.text_input_end:
            await self._finish_utterance(request)
            await self._end(request)

    async def cancel_tts(self) -> None:
        """Interrupt the active request: a flush, or the extension stops."""
        request = self.request
        if request is None:
            return
        if request.reason is None:
            request.reason = TTSAudioEndReason.INTERRUPTED
            if self.client is not None and request.utterance is not None:
                self.client.cancel(request.utterance)
        # If the request is already ending, this waits for the same task.
        await self._end(request)

    async def _speak(self, request: Request, text: str) -> None:
        """Send text; over the limit it starts another vendor request."""
        assert self.client is not None
        utterance = request.utterance
        if utterance is not None and (
            utterance.length + text_length(text)
            > self.config.params.max_request_chars
        ):
            # Wait for the audio so far, so the parts stay in order.
            await self._finish_utterance(request)
            if request.reason is not None:
                return
        if request.utterance is None:
            request.utterance = Utterance()
            self.client.submit(request.utterance)
            request.player = asyncio.create_task(
                self._play(request, request.utterance)
            )
        self.metrics_add_output_characters(len(text))
        request.utterance.add_text(text)

    async def _finish_utterance(self, request: Request) -> None:
        if request.utterance is not None and request.player is not None:
            request.utterance.finish()
            # wait() leaves the player alone when a flush cancels this task.
            await asyncio.wait({request.player})
            request.utterance = None

    async def _play(self, request: Request, utterance: Utterance) -> None:
        assert self.client is not None
        try:
            async for chunk in utterance:
                if request.reason is not None:
                    return
                await self._send_audio(request, utterance, chunk)
            error = utterance.error
        except Exception as exc:
            self.client.cancel(utterance)
            error = AniwaffleTTSError(
                "output_failed", f"TEN refused the audio ({type(exc).__name__})"
            )
        if error is None or request.reason is not None:
            return

        # Text that is still to come starts a new vendor request.
        request.utterance = None
        request.failed = True
        if error.fatal:
            await self._end(request, error)
        else:
            await self.send_tts_error(request.id, self._module_error(error))

    async def _send_audio(
        self, request: Request, utterance: Utterance, chunk: AudioChunk
    ) -> None:
        if request.audio_started_at is None:
            self._channels = chunk.channels
            request.audio_started_at = time.monotonic()
            await self.send_tts_audio_start(request.id)
            if request.reason is None:
                ttfb = chunk.received_at - (utterance.first_text_at or 0)
                await self.send_tts_ttfb_metrics(
                    request_id=request.id, ttfb_ms=round(ttfb * 1000)
                )
            if request.reason is not None:
                return
        # The PCM is whole frames, so the base sends all of it.
        await self.send_tts_audio_data(chunk.pcm)
        request.audio_bytes += len(chunk.pcm)
        self.metrics_add_recv_audio_chunks(chunk.pcm)
        if self.config.dump:
            await self._dump(request, chunk.pcm)

    async def _dump(self, request: Request, pcm: bytes) -> None:
        if not request.dump_path:
            # Different request IDs can give the same safe name.
            name = re.sub(r"[^\w.-]", "_", request.id, flags=re.ASCII)[:80]
            request.dump_path = os.path.join(
                self.config.dump_path,
                f"aniwaffle_dump_{name}_{uuid.uuid4().hex[:8]}.pcm",
            )
        try:
            os.makedirs(self.config.dump_path, exist_ok=True)
            await asyncio.to_thread(write_pcm_to_file, pcm, request.dump_path)
        except OSError as exc:
            self.config.dump = False
            self.ten_env.log_warn(f"PCM dump switched off: {exc.strerror}")

    async def _end(
        self, request: Request, error: AniwaffleTTSError | None = None
    ) -> None:
        """The one place where a request ends. The first caller decides how."""
        if request.ending is None:
            if request.reason is None:
                request.reason = TTSAudioEndReason.REQUEST_END
                if error is not None or request.failed:
                    request.reason = TTSAudioEndReason.ERROR
                    self._failed.append(request.id)
                    self._drop_late_text(request.id)
            # A task of its own, so a flush cannot cut the events short.
            request.ending = asyncio.create_task(self._settle(request, error))
        await asyncio.shield(request.ending)

    async def _settle(
        self, request: Request, error: AniwaffleTTSError | None
    ) -> None:
        interrupted = request.reason == TTSAudioEndReason.INTERRUPTED
        if interrupted and request.player is not None:
            await asyncio.wait({request.player}, timeout=FLUSH_TIMEOUT_SEC)
            request.player.cancel()
            await asyncio.wait({request.player})
        if self._stopping:
            return  # Nobody waits for an end.
        try:
            if error is not None:
                await self.send_tts_error(request.id, self._module_error(error))
            now = time.monotonic()
            interval = now - (request.audio_started_at or now)
            rate = self.config.params.sample_rate * 2 * self._channels
            duration_ms = request.audio_bytes * 1000 // rate
            await self.send_tts_audio_end(
                request_id=request.id,
                request_event_interval_ms=int(interval * 1000),
                request_total_audio_duration_ms=duration_ms,
                reason=request.reason,
            )
            await self.send_usage_metrics(request.id)
        finally:
            # After a flush the base class cleans up the request itself.
            if not interrupted:
                await self.finish_request(request.id, reason=request.reason)

    def _module_error(self, error: AniwaffleTTSError) -> ModuleError:
        vendor_id = error.request_id
        metadata = {"vendor_request_id": vendor_id} if vendor_id else {}
        code = ModuleErrorCode.NON_FATAL_ERROR
        if error.fatal:
            code = ModuleErrorCode.FATAL_ERROR
        return ModuleError(
            module=ModuleType.TTS,
            code=int(code.value),
            message=error.message,
            vendor_info=ModuleErrorVendorInfo(
                vendor=self.vendor(), code=error.code, message=error.message
            ),
            metadata=metadata,
        )

    async def _on_status(
        self,
        status: str,
        error: AniwaffleTTSError | None = None,
        seconds: float = 0.0,
    ) -> None:
        """Report the connection; the client calls this."""
        text = f"vendor_status_changed: {status}"
        self.ten_env.log_info(text, category=LOG_CATEGORY_VENDOR)
        if status == "connecting":
            await self.on_connecting()
        elif status == "connected":
            await self.on_connected()
            await self.metrics_connect_delay(round(seconds * 1000))
        elif error is None:
            await self.on_disconnected(code=0, message="closed")
        else:
            module_error = self._module_error(error)
            if status == "failed":
                await self.send_tts_error("", module_error)
                return
            await self.on_disconnected(
                code=module_error.code,
                message=error.message,
                vendor_info=module_error.vendor_info,
            )
