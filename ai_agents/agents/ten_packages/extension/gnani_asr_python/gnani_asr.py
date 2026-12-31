from __future__ import annotations

import asyncio
import json
from typing import Any

import websockets
from websockets.exceptions import ConnectionClosed

from .config import GnaniASRConfig


class GnaniASRError(Exception):
    def __init__(self, message: str, code: str = "") -> None:
        super().__init__(message)
        self.message = message
        self.code = code


class GnaniASRClient:
    """Small protocol adapter for Gnani's Prisma realtime WebSocket."""

    def __init__(self, config: GnaniASRConfig) -> None:
        self.config = config
        self.ws: Any | None = None
        self.request_id = ""

    def _headers(self) -> dict[str, str]:
        headers = {
            "x-api-key-id": self.config.api_key,
            "model": self.config.model,
            "language_code": self.config.language_code,
            "x-sample-rate": str(self.config.sample_rate),
            "format": self.config.output_format,
            "x-idle-timeout-sec": str(self.config.idle_timeout_sec),
            "x-vad-threshold": str(self.config.vad_threshold),
            "x-min-silence-ms": str(self.config.min_silence_ms),
            "x-min-speech-ms": str(self.config.min_speech_ms),
            "x-min-segment-ms": str(self.config.min_segment_ms),
            "x-min-energy-threshold": str(self.config.min_energy_threshold),
            "x-vad-min-volume": str(self.config.vad_min_volume),
        }
        if self.config.max_speech_sec is not None:
            headers["x-max-speech-s"] = str(self.config.max_speech_sec)
        for key, value in self.config.params.items():
            if key.startswith("x-") or key in {
                "keyterms",
                "topic",
                "previous_text",
                "speaker_names",
                "itn_native_numerals",
                "enable_substitution",
                "substitution_map",
                "bias_list",
                "bias_score",
                "x-api-request-id",
            }:
                headers[key] = (
                    json.dumps(value, ensure_ascii=False)
                    if isinstance(value, (list, dict))
                    else str(value)
                )
        return headers

    async def connect(self) -> dict[str, Any]:
        await self.close()
        try:
            self.ws = await websockets.connect(
                self.config.url,
                additional_headers=self._headers(),
                max_size=1024 * 1024,
                open_timeout=20,
            )
            message = await asyncio.wait_for(self.ws.recv(), timeout=20)
            if isinstance(message, bytes):
                raise GnaniASRError("Gnani returned binary handshake data")
            payload = json.loads(message)
            if payload.get("type") == "error":
                raise GnaniASRError(
                    str(payload.get("message", "Gnani STT connection failed")),
                    str(payload.get("code", "")),
                )
            if payload.get("type") != "connected":
                raise GnaniASRError("Gnani STT did not confirm the connection")
            self.request_id = str(payload.get("request_id", ""))
            return payload
        except GnaniASRError:
            await self.close()
            raise
        except Exception as exc:
            await self.close()
            raise GnaniASRError(str(exc)) from exc

    async def send_audio(self, audio: bytes) -> None:
        await self._send(audio)

    async def send_control(self, control: dict[str, Any]) -> None:
        await self._send(json.dumps(control))

    async def _send(self, data: bytes | str) -> None:
        if self.ws is None:
            raise GnaniASRError("Gnani STT connection is not ready")
        try:
            await self.ws.send(data)
        except (ConnectionClosed, OSError) as exc:
            raise GnaniASRError(str(exc)) from exc

    async def recv(self) -> dict[str, Any]:
        if self.ws is None:
            raise GnaniASRError("Gnani STT connection is not ready")
        try:
            message = await self.ws.recv()
            if isinstance(message, bytes):
                raise GnaniASRError("Gnani STT returned unexpected binary data")
            payload = json.loads(message)
            if payload.get("type") == "error":
                raise GnaniASRError(
                    str(payload.get("message", "Gnani STT error")),
                    str(payload.get("code", "")),
                )
            return payload
        except GnaniASRError:
            raise
        except Exception as exc:
            raise GnaniASRError(str(exc)) from exc

    async def close(self) -> None:
        ws, self.ws = self.ws, None
        if ws is not None:
            try:
                await ws.close()
            except Exception:
                pass
