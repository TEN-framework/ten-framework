from __future__ import annotations

import asyncio
import json
from typing import Any
from urllib.parse import urlencode, urlsplit, urlunsplit

import websockets
from websockets.exceptions import ConnectionClosed

from .config import MurfASRConfig


class MurfASRError(Exception):
    def __init__(self, message: str, code: str = "") -> None:
        super().__init__(message)
        self.message = message
        self.code = code


class MurfASRClient:
    """Protocol adapter for Murf's persistent streaming STT WebSocket."""

    def __init__(self, config: MurfASRConfig) -> None:
        self.config = config
        self.ws: Any | None = None
        self.request_id = ""

    def _url(self) -> str:
        parsed = urlsplit(self.config.url)
        query: dict[str, str] = {
            "model": self.config.model,
            "language": self.config.language,
            "commit_mode": self.config.commit_mode,
            "text_formatting": str(self.config.text_formatting).lower(),
            "diarize": str(self.config.diarize).lower(),
            "bvc": str(self.config.bvc).lower(),
            "alpha": str(self.config.alpha),
        }
        if self.config.mode:
            query["mode"] = self.config.mode
        if self.config.keyterms:
            query["keyterms"] = json.dumps(
                self.config.keyterms, ensure_ascii=False
            )
        for key, value in self.config.params.items():
            if key not in {"api_key", "url", "base_url"}:
                query[key] = str(value)
        return urlunsplit(
            (parsed.scheme, parsed.netloc, parsed.path, urlencode(query), "")
        )

    async def connect(self) -> dict[str, Any]:
        await self.close()
        try:
            self.ws = await websockets.connect(
                self._url(),
                additional_headers={"api-key": self.config.api_key},
                max_size=1024 * 1024,
                open_timeout=20,
            )
            started = await asyncio.wait_for(self.ws.recv(), timeout=20)
            if isinstance(started, bytes):
                raise MurfASRError("Murf returned binary session metadata")
            payload = json.loads(started)
            if payload.get("type") == "Error":
                raise MurfASRError(
                    str(payload.get("message", "Murf STT session failed")),
                    str(payload.get("code", "")),
                )
            if payload.get("type") != "SessionStarted":
                raise MurfASRError("Murf STT did not send SessionStarted")
            self.request_id = str(
                payload.get("request_id", payload.get("session_id", ""))
            )
            await self.send_control(
                {
                    "type": "AudioConfig",
                    "codec": "pcm_s16le",
                    "sample_rate": self.config.sample_rate,
                    "channels": self.config.channels,
                }
            )
            return payload
        except MurfASRError:
            await self.close()
            raise
        except Exception as exc:
            await self.close()
            raise MurfASRError(str(exc)) from exc

    async def send_audio(self, audio: bytes) -> None:
        await self._send(audio)

    async def send_control(self, control: dict[str, Any]) -> None:
        await self._send(json.dumps(control))

    async def _send(self, data: bytes | str) -> None:
        if self.ws is None:
            raise MurfASRError("Murf STT connection is not ready")
        try:
            await self.ws.send(data)
        except (ConnectionClosed, OSError) as exc:
            raise MurfASRError(str(exc)) from exc

    async def recv(self) -> dict[str, Any]:
        if self.ws is None:
            raise MurfASRError("Murf STT connection is not ready")
        try:
            raw = await self.ws.recv()
            if isinstance(raw, bytes):
                raise MurfASRError("Murf STT returned unexpected binary data")
            payload = json.loads(raw)
            if payload.get("type") == "Error":
                raise MurfASRError(
                    str(payload.get("message", "Murf STT error")),
                    str(payload.get("code", "")),
                )
            return payload
        except MurfASRError:
            raise
        except Exception as exc:
            raise MurfASRError(str(exc)) from exc

    async def close(self) -> None:
        ws, self.ws = self.ws, None
        if ws is not None:
            try:
                await ws.close()
            except Exception:
                pass
