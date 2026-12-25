from __future__ import annotations

import asyncio
import base64
import json
import time
from typing import Any, AsyncIterator

import websockets

from .config import GnaniTTSConfig


class GnaniTTSError(Exception):
    def __init__(self, message: str, code: str = "") -> None:
        super().__init__(message)
        self.message = message
        self.code = code


class GnaniTTSClient:
    """Reusable, serialized client for Gnani Timbre's realtime WebSocket."""

    def __init__(self, config: GnaniTTSConfig) -> None:
        self.config = config
        self.ws: Any | None = None
        self._request_lock = asyncio.Lock()
        self.before_send = None

    async def connect(self) -> None:
        if self.ws is not None:
            return
        try:
            self.ws = await websockets.connect(
                self.config.url,
                additional_headers={"X-API-Key-ID": self.config.api_key},
                max_size=1024 * 1024 * 16,
                open_timeout=20,
            )
        except Exception as exc:
            self.ws = None
            raise GnaniTTSError(str(exc)) from exc

    def _request(self, text: str) -> dict[str, Any]:
        audio_config = {
            "sample_rate": self.config.sample_rate,
            "num_channels": self.config.channels,
            "sample_width": self.config.sample_width,
            "encoding": self.config.encoding,
            "container": self.config.container,
        }
        request: dict[str, Any] = {
            "text": text,
            "voice": self.config.voice,
            "model": self.config.model,
            "language": self.config.language,
            "speed": self.config.speed,
            "audio_config": audio_config,
        }
        for key, value in self.config.params.items():
            if key not in request and key not in {"api_key", "url", "base_url"}:
                request[key] = value
        return request

    async def synthesize(self, text: str) -> AsyncIterator[dict[str, Any]]:
        if len(text) > 2048:
            raise GnaniTTSError(
                "Gnani TTS text exceeds the 2,048 character limit"
            )
        async with self._request_lock:
            request_sent = False
            for attempt in range(2):
                await self.connect()
                if self.ws is None:
                    raise GnaniTTSError("Gnani TTS connection is not ready")
                try:
                    request_data = json.dumps(
                        self._request(text), ensure_ascii=False
                    )
                    if self.before_send is not None and not request_sent:
                        self.before_send()
                        request_sent = True
                    await self.ws.send(request_data)
                    saw_audio = False
                    while True:
                        raw = await self.ws.recv()
                        received_monotonic = time.monotonic()
                        if isinstance(raw, bytes):
                            raise GnaniTTSError(
                                "Gnani TTS returned binary JSON data"
                            )
                        message = json.loads(raw)
                        message_type = message.get("type")
                        if message_type == "error":
                            raise GnaniTTSError(
                                str(
                                    message.get(
                                        "message",
                                        "Gnani TTS synthesis failed",
                                    )
                                ),
                                str(
                                    message.get(
                                        "code", message.get("error", "")
                                    )
                                ),
                            )
                        if message_type == "audio":
                            data = message.get("data") or {}
                            encoded = data.get("audio", "")
                            try:
                                audio = base64.b64decode(encoded, validate=True)
                            except (ValueError, TypeError) as exc:
                                raise GnaniTTSError(
                                    "Gnani TTS returned invalid audio"
                                ) from exc
                            if audio:
                                saw_audio = True
                                yield {
                                    "type": "audio",
                                    "audio": audio,
                                    "chunk_index": data.get("chunk_index", 0),
                                    "_received_monotonic": received_monotonic,
                                }
                        elif message_type == "start":
                            yield message
                        elif message_type == "complete":
                            if not saw_audio and attempt == 0:
                                await self.close()
                                break
                            return
                except GnaniTTSError:
                    raise
                except Exception as exc:
                    await self.close()
                    raise GnaniTTSError(str(exc)) from exc

    async def close(self) -> None:
        ws, self.ws = self.ws, None
        if ws is not None:
            try:
                await ws.close()
            except Exception:
                pass
