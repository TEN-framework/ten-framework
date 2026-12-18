#
# This file is part of TEN Framework, an open source project.
# Licensed under the Apache License, Version 2.0.
# See the LICENSE file for more information.
#
"""WebSocket streaming recognition client for Spero STT."""

from __future__ import annotations

import asyncio
import json
from abc import ABC, abstractmethod
from typing import Any

import websockets
from ten_ai_base.const import LOG_CATEGORY_TRANSCRIPTS, LOG_CATEGORY_VENDOR
from ten_ai_base.timeline import AudioTimeline
from ten_runtime import AsyncTenEnv
from websockets.exceptions import InvalidStatus
from websockets.protocol import State

from .config import SperoASRConfig
from .const import SPERO_CHANNELS, SPERO_SAMPLE_RATE


class SperoASRConnectionError(Exception):
    """Raised when the Spero STT WebSocket fails during handshake."""

    def __init__(self, status_code: int | None, message: str):
        self.status_code = status_code
        self.message = message
        super().__init__(message)


class SperoASRRecognitionCallback(ABC):
    """Callback interface for Spero STT WebSocket events."""

    @abstractmethod
    async def on_open(self) -> None:
        pass

    @abstractmethod
    async def on_partial_result(self, message_data: dict[str, Any]) -> None:
        pass

    @abstractmethod
    async def on_final_result(self, message_data: dict[str, Any]) -> None:
        pass

    @abstractmethod
    async def on_usage(self, message_data: dict[str, Any]) -> None:
        pass

    @abstractmethod
    async def on_session_summary(self, message_data: dict[str, Any]) -> None:
        pass

    @abstractmethod
    async def on_error(
        self, error_msg: str, error_code: int | str | None = None
    ) -> None:
        pass

    @abstractmethod
    async def on_close(
        self, close_code: int | None = None, reason: str = ""
    ) -> None:
        pass


def _extract_close_info(exc: Exception) -> tuple[int | None, str]:
    """Extract close code and reason across websockets versions."""
    for attr in ("rcvd", "sent"):
        frame = getattr(exc, attr, None)
        code = getattr(frame, "code", None)
        if isinstance(code, int):
            reason = str(getattr(frame, "reason", "") or "")
            return code, reason or str(exc)
    code = getattr(exc, "code", None)
    reason = str(getattr(exc, "reason", "") or str(exc))
    return (code if isinstance(code, int) else None), reason


class SperoASRRecognition:
    """Async WebSocket client for Spero ``/v1/audio/stream``."""

    def __init__(
        self,
        config: SperoASRConfig,
        audio_timeline: AudioTimeline,
        ten_env: AsyncTenEnv,
        callback: SperoASRRecognitionCallback,
    ):
        self.config = config
        self.audio_timeline = audio_timeline
        self.ten_env = ten_env
        self.callback = callback
        self.websocket: Any = None
        self.is_started = False
        self.ready_event = asyncio.Event()
        self.flush_event = asyncio.Event()
        self.done_event = asyncio.Event()
        self.final_payload: dict[str, Any] | None = None
        self._message_task: asyncio.Task[None] | None = None
        self._open_notified = False

    def _build_url(self) -> str:
        return self.config.get_websocket_url()

    def _build_headers(self) -> dict[str, str]:
        return self.config.get_headers()

    async def start(self, timeout: int = 10) -> None:
        """Open WebSocket with Bearer auth and await ``ready`` event."""
        url = self._build_url()
        headers = self._build_headers()
        self.ten_env.log_info(f"Connecting to Spero STT: {url}")

        try:
            self.websocket = await websockets.connect(
                url,
                additional_headers=headers,
                open_timeout=timeout,
            )
        except InvalidStatus as exc:
            status_code = getattr(
                getattr(exc, "response", None), "status_code", None
            )
            raise SperoASRConnectionError(
                status_code=int(status_code) if status_code else None,
                message=str(exc),
            ) from exc

        try:
            self.is_started = True
            self.ready_event.clear()
            self.flush_event.clear()
            self.done_event.clear()
            self.final_payload = None
            self._open_notified = False

            first_message = await asyncio.wait_for(
                self.websocket.recv(), timeout=timeout
            )
            if isinstance(first_message, bytes):
                raise RuntimeError(
                    "Unexpected binary message during Spero STT startup"
                )
            first_event = json.loads(first_message)
            self.ten_env.log_debug(
                f"vendor_result: startup: {first_message}",
                category=LOG_CATEGORY_VENDOR,
            )
            event_type = first_event.get("type")
            if event_type == "error":
                raise SperoASRConnectionError(
                    status_code=first_event.get("code"),
                    message=str(
                        first_event.get("message", "Spero STT startup error")
                    ),
                )
            if event_type != "ready":
                raise RuntimeError(
                    f"Unexpected Spero STT startup event: "
                    f"type={event_type!r}, payload={first_message!r}"
                )

            self.ready_event.set()
            self._open_notified = True
            await self.callback.on_open()
            self._message_task = asyncio.create_task(self._message_handler())
        except Exception:
            self.is_started = False
            if self.websocket is not None:
                try:
                    await self.websocket.close()
                except Exception:
                    pass
                self.websocket = None
            raise

    async def _message_handler(self) -> None:
        close_code: int | None = None
        close_reason = ""
        try:
            async for message in self.websocket:
                if isinstance(message, bytes):
                    continue
                event = json.loads(message)
                self.ten_env.log_debug(
                    f"vendor_result: on_recognized: {message}",
                    category=LOG_CATEGORY_TRANSCRIPTS,
                )
                event_type = event.get("type", "")
                if event_type == "ready":
                    self.ready_event.set()
                    if not self._open_notified:
                        self._open_notified = True
                        await self.callback.on_open()
                elif event_type == "partial":
                    await self.callback.on_partial_result(event)
                elif event_type == "final":
                    self.final_payload = event
                    await self.callback.on_final_result(event)
                    self.flush_event.set()
                elif event_type == "usage":
                    await self.callback.on_usage(event)
                elif event_type == "session_summary":
                    await self.callback.on_session_summary(event)
                    self.done_event.set()
                    self.flush_event.set()
                elif event_type == "error":
                    await self.callback.on_error(
                        str(event.get("message", "Unknown error")),
                        event.get("code"),
                    )
                    self.flush_event.set()
        except websockets.exceptions.ConnectionClosed as exc:
            close_code, close_reason = _extract_close_info(exc)
            self.ten_env.log_info(
                f"Spero STT websocket closed (code={close_code}): "
                f"{close_reason}"
            )
        except Exception as exc:
            await self.callback.on_error(
                f"WebSocket message handler error: {exc}"
            )
        finally:
            self.is_started = False
            self.flush_event.set()
            await self.callback.on_close(close_code, close_reason)

    async def send_audio_frame(self, audio_data: bytes) -> None:
        """Send raw 16 kHz mono PCM16 bytes over the WebSocket."""
        if not self.websocket or not self.is_connected():
            raise RuntimeError("WebSocket not connected")
        await self.ready_event.wait()

        sample_rate = int(
            self.config.params.get("sample_rate", SPERO_SAMPLE_RATE)
        )
        bytes_per_ms = sample_rate / 1000 * 2 * SPERO_CHANNELS
        duration_ms = (
            int(len(audio_data) / bytes_per_ms) if bytes_per_ms > 0 else 0
        )
        self.audio_timeline.add_user_audio(duration_ms)
        await self.websocket.send(audio_data)

    async def send_flush(self) -> None:
        """Send client ``flush`` control frame to finalize current audio."""
        if self.websocket and self.is_connected():
            self.flush_event.clear()
            self.final_payload = None
            await self.websocket.send(json.dumps({"type": "flush"}))

    async def wait_for_flush(self, timeout_ms: int) -> dict[str, Any] | None:
        """Wait for a ``final`` (or terminal) event after ``flush``."""
        try:
            await asyncio.wait_for(
                self.flush_event.wait(), timeout=timeout_ms / 1000.0
            )
        except TimeoutError:
            return None
        return self.final_payload

    async def send_stop(self) -> None:
        """Send client ``stop`` control frame to end the session gracefully."""
        if self.websocket and self.is_connected():
            await self.websocket.send(json.dumps({"type": "stop"}))

    async def close(self) -> None:
        """Send stop frame if open, close WebSocket, and cancel reader task."""
        if self.websocket:
            try:
                if self.is_connected():
                    await self.send_stop()
            except Exception:
                pass
            try:
                if self.websocket.state == State.OPEN:
                    await self.websocket.close()
            except Exception as exc:
                self.ten_env.log_info(f"Error closing websocket: {exc}")
            self.websocket = None
        if self._message_task and not self._message_task.done():
            self._message_task.cancel()
            try:
                await self._message_task
            except asyncio.CancelledError:
                pass
        self.is_started = False

    def is_connected(self) -> bool:
        """Return True when the WebSocket is started and open."""
        return (
            self.is_started
            and self.websocket is not None
            and self.websocket.state == State.OPEN
        )
