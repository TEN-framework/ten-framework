import asyncio
import json
import time
from abc import ABC, abstractmethod
from array import array
from typing import Any
from urllib.parse import urlencode

import websockets
from websockets.protocol import State

from ten_ai_base.const import LOG_CATEGORY_TRANSCRIPTS, LOG_CATEGORY_VENDOR
from ten_ai_base.timeline import AudioTimeline
from ten_runtime import AsyncTenEnv

from .const import AUDIBLE_PEAK, YOOB_SAMPLE_RATE


class YoobASRError(Exception):
    """An error event or a refused handshake from the Yoob socket."""

    def __init__(
        self,
        message: str,
        code: str | None = None,
        status_code: int | None = None,
    ):
        super().__init__(message)
        self.code = code
        self.status_code = status_code


class YoobASRRecognitionCallback(ABC):
    @abstractmethod
    async def on_open(self):
        pass

    @abstractmethod
    async def on_partial(self, message_data: dict[str, Any]):
        pass

    @abstractmethod
    async def on_final(self, message_data: dict[str, Any]):
        pass

    @abstractmethod
    async def on_error(self, error_msg: str, error_code: str | None = None):
        pass

    @abstractmethod
    async def on_close(self):
        pass


class YoobASRRecognition:
    """One Yoob streaming transcription session.

    The socket stays open across turns (up to an hour of audio): `{"type":
    "end"}` closes the current utterance and its final follows, while the
    session keeps listening. The session counts as connected only once the
    server's `ready` event has arrived.
    """

    def __init__(
        self,
        api_key: str,
        audio_timeline: AudioTimeline,
        ten_env: AsyncTenEnv,
        config: dict[str, Any],
        language: str,
        callback: YoobASRRecognitionCallback,
    ):
        self.api_key = api_key
        self.audio_timeline = audio_timeline
        self.ten_env = ten_env
        self.config = config or {}
        self.language = language
        self.callback = callback
        self.websocket = None
        self.is_started = False
        self.session_id: str | None = None
        # The server reported speech (vad or partial) not finalized yet.
        self.speech_reported = False
        # Audible audio was sent since the last final.
        self.audible_since_final = False
        self.final_event = asyncio.Event()
        self._message_task: asyncio.Task | None = None

    @property
    def utterance_open(self) -> bool:
        """Speech went out that has no final yet."""
        return self.speech_reported or self.audible_since_final

    def build_url(self) -> str:
        base_url = self.config.get(
            "base_url", "wss://tts-api.yoob.com/v1/audio/transcriptions/stream"
        )
        query: dict[str, Any] = {
            "model": self.config.get("model", "yoob-asr-turbo-v1")
        }
        if self.language:
            query["language"] = self.language
        for key in ("vocabulary", "accuracy"):
            value = self.config.get(key)
            if value:
                query[key] = (
                    ",".join(value) if isinstance(value, list) else value
                )
        return f"{base_url}?{urlencode(query)}"

    async def start(self, timeout: int = 10) -> None:
        url = self.build_url()
        self.ten_env.log_info(
            f"Connecting to Yoob STT: {url}", category=LOG_CATEGORY_VENDOR
        )
        started = time.monotonic()
        try:
            self.websocket = await websockets.connect(
                url,
                additional_headers={"Authorization": f"Bearer {self.api_key}"},
                open_timeout=timeout,
            )
        except websockets.exceptions.InvalidStatus as e:
            status = e.response.status_code
            raise YoobASRError(
                f"Yoob STT refused the connection (HTTP {status})",
                code=str(status),
                status_code=status,
            ) from None
        opened = time.monotonic()
        try:
            self.speech_reported = False
            self.audible_since_final = False
            self.final_event.clear()
            first_message = await asyncio.wait_for(
                self.websocket.recv(), timeout=timeout
            )
            if isinstance(first_message, bytes):
                raise YoobASRError(
                    "Unexpected binary message during Yoob STT startup"
                )
            first_event = json.loads(first_message)
            self.ten_env.log_debug(
                f"vendor_result: startup: {first_message}",
                category=LOG_CATEGORY_VENDOR,
            )
            if first_event.get("type") == "error":
                raise YoobASRError(
                    str(first_event.get("message") or "Yoob STT error"),
                    code=first_event.get("code"),
                )
            if first_event.get("type") != "ready":
                raise YoobASRError(
                    f"Unexpected Yoob STT startup event: {first_message!r}"
                )
            self.session_id = first_event.get("id")
            self.ten_env.log_info(
                f"Yoob STT session {self.session_id}: socket open in "
                f"{(opened - started) * 1000:.0f} ms, ready after "
                f"{(time.monotonic() - opened) * 1000:.0f} ms",
                category=LOG_CATEGORY_VENDOR,
            )
            # Audio is accepted from here on.
            self.is_started = True
            self._message_task = asyncio.create_task(self._message_handler())
            await self.callback.on_open()
        except Exception:
            self.is_started = False
            if self._message_task is not None:
                self._message_task.cancel()
            if self.websocket is not None:
                try:
                    await self.websocket.close()
                except Exception:
                    pass
                self.websocket = None
            raise

    async def _message_handler(self) -> None:
        try:
            async for message in self.websocket:
                if isinstance(message, bytes):
                    continue
                event = json.loads(message)
                event_type = event.get("type", "")
                if event_type in ("partial", "final"):
                    self.ten_env.log_debug(
                        f"vendor_result: on_recognized: {message}",
                        category=LOG_CATEGORY_TRANSCRIPTS,
                    )
                if event_type == "vad":
                    if event.get("speech"):
                        self.speech_reported = True
                elif event_type == "partial":
                    if event.get("text"):
                        self.speech_reported = True
                    await self.callback.on_partial(event)
                elif event_type == "final":
                    self.speech_reported = False
                    self.audible_since_final = False
                    await self.callback.on_final(event)
                    self.final_event.set()
                elif event_type == "error":
                    await self.callback.on_error(
                        str(event.get("message") or "Unknown error"),
                        event.get("code"),
                    )
        except websockets.exceptions.ConnectionClosedOK as e:
            # A completed close handshake is not an error.
            self.ten_env.log_info(
                f"vendor_status_changed: Yoob STT closed: {e}",
                category=LOG_CATEGORY_VENDOR,
            )
        except websockets.exceptions.ConnectionClosedError as e:
            await self.callback.on_error(
                f"Yoob STT connection closed abnormally: {e}",
                "connection_closed",
            )
        except Exception as e:  # CancelledError is not an Exception
            await self.callback.on_error(
                f"WebSocket message handler error: {e}", "handler_error"
            )
        finally:
            self.is_started = False
            await self.callback.on_close()

    async def send_audio_frame(self, audio_data: bytes) -> None:
        if not self.websocket or not self.is_connected():
            raise RuntimeError("WebSocket not connected")
        await self.websocket.send(audio_data)
        # Only audio handed to the socket counts toward the timeline.
        bytes_per_ms = YOOB_SAMPLE_RATE / 1000 * 2
        self.audio_timeline.add_user_audio(int(len(audio_data) / bytes_per_ms))
        if not self.audible_since_final and len(audio_data) >= 2:
            samples = array(
                "h", audio_data[: len(audio_data) - len(audio_data) % 2]
            )
            if max(map(abs, samples), default=0) >= AUDIBLE_PEAK:
                self.audible_since_final = True

    async def end_utterance(self) -> None:
        """Ask for the current utterance's final now; the session stays open."""
        if self.websocket and self.is_connected():
            self.final_event.clear()
            await self.websocket.send(json.dumps({"type": "end"}))

    async def wait_for_final(self, timeout_ms: int) -> bool:
        try:
            await asyncio.wait_for(self.final_event.wait(), timeout_ms / 1000)
        except asyncio.TimeoutError:
            return False
        return True

    async def close(self) -> None:
        self.is_started = False
        if self.websocket:
            try:
                if self.websocket.state == State.OPEN:
                    await self.websocket.close()
            except Exception as e:
                self.ten_env.log_info(f"Error closing websocket: {e}")
        if self._message_task and not self._message_task.done():
            self._message_task.cancel()
            try:
                await self._message_task
            except asyncio.CancelledError:
                pass
        self._message_task = None

    def is_connected(self) -> bool:
        return (
            self.is_started
            and self.websocket is not None
            and self.websocket.state == State.OPEN
        )
