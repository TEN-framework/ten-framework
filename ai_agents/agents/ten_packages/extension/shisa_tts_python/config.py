#
# This file is part of TEN Framework, an open source project.
# Licensed under the Apache License, Version 2.0.
# See the LICENSE file for more information.
#
import copy
import math
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from pydantic import BaseModel, Field
from ten_ai_base import utils

DEFAULT_BASE_URL = "wss://api.shisa.ai"
WS_PATH = "/ws/tts/realtime"
DEFAULT_URL = f"{DEFAULT_BASE_URL}{WS_PATH}"
DEFAULT_VOICE_ID = "61ba1141-60aa-4bc3-a3b3-be1ec20700b3"
# Shisa synthesizes 24 kHz audio unless a voice-supported override is sent.
DEFAULT_SAMPLE_RATE = 24000
# Shisa rejects tts.speak text above this many characters.
MAX_TEXT_CHARS = 5000

# Fields that select the endpoint or authenticate; never sent in a session.
_ENDPOINT_KEYS = {"api_key", "url", "base_url"}
# Fields the extension owns; params cannot override them.
_OWNED_SESSION_KEYS = {"format", "audio_transport"}


def redact_url(value: str | None) -> str | None:
    """Drop user-info, query and fragment so a URL can be logged safely."""
    if not value:
        return value
    try:
        parts = urlsplit(value)
        if not parts.hostname:
            return "[REDACTED_URL]"
        netloc = parts.hostname
        if parts.port is not None:
            netloc = f"{netloc}:{parts.port}"
        return urlunsplit((parts.scheme, netloc, parts.path, "", ""))
    except ValueError:
        return "[REDACTED_URL]"


def _positive_int(value: Any, name: str) -> int:
    """Accept ints and integral strings; reject bools, floats and junk."""
    if isinstance(value, bool):
        raise ValueError(f"{name} must be an integer")
    if isinstance(value, str) and value.strip().isdigit():
        value = int(value)
    if not isinstance(value, int) or not 8000 <= value <= 48000:
        raise ValueError(f"{name} must be an integer between 8000 and 48000")
    return value


class ShisaTTSConfig(BaseModel):
    """Configuration for Shisa AI WebSocket streaming TTS."""

    dump: bool = False
    dump_path: str = "/tmp"
    url: str = ""
    headers: dict[str, Any] = Field(default_factory=dict)
    params: dict[str, Any] = Field(default_factory=dict)
    sample_rate: int = DEFAULT_SAMPLE_RATE

    def update_params(self) -> None:
        """Normalize endpoint, voice, sample rate and session params."""
        params = dict(self.params)
        params.pop("text", None)
        base_url = params.pop("base_url", None)
        nested_url = params.pop("url", None)
        if not self.url:
            if nested_url:
                self.url = str(nested_url)
            elif base_url:
                self.url = f"{str(base_url).rstrip('/')}{WS_PATH}"
            else:
                self.url = DEFAULT_URL

        if not params.get("voice_id"):
            params["voice_id"] = DEFAULT_VOICE_ID
        for key in _OWNED_SESSION_KEYS:
            params.pop(key, None)

        # 0 or the default asks Shisa for its own 24 kHz output. Fixed-rate
        # voices reject explicit overrides, so only a different rate is sent.
        rate = params.pop("sample_rate", None)
        if rate in (None, "", 0, "0"):
            self.sample_rate = DEFAULT_SAMPLE_RATE
        else:
            self.sample_rate = _positive_int(rate, "sample_rate")
            if self.sample_rate != DEFAULT_SAMPLE_RATE:
                params["sample_rate"] = self.sample_rate
        if "temperature" in params:
            value = params["temperature"]
            if (
                isinstance(value, bool)
                or not isinstance(value, (int, float))
                or not math.isfinite(value)
                or value < 0
            ):
                raise ValueError("temperature must be a non-negative number")
        self.params = params

    def api_key(self) -> str:
        return str(dict(self.params).get("api_key") or "")

    def auth_headers(self) -> dict[str, str]:
        headers: dict[str, str] = {}
        if self.api_key():
            headers["Authorization"] = f"Bearer {self.api_key()}"
        # Explicit headers win over the generated authorization header.
        headers.update({str(k): str(v) for k, v in dict(self.headers).items()})
        return headers

    def session_update(self) -> dict[str, Any]:
        session = {
            key: value
            for key, value in dict(self.params).items()
            if key not in _ENDPOINT_KEYS
        }
        session["format"] = "pcm"
        session["audio_transport"] = "binary"
        return {"type": "session.update", "id": "cfg", "session": session}

    def validate_config(self) -> None:
        headers = {k.lower(): v for k, v in dict(self.headers).items()}
        if not self.api_key() and not headers.get("authorization"):
            raise ValueError(
                "api_key or an Authorization header is required for Shisa TTS"
            )
        parts = urlsplit(self.url or "")
        if parts.scheme not in {"ws", "wss"} or not parts.hostname:
            raise ValueError("url must be a ws:// or wss:// URL with a host")
        if parts.username or parts.password or parts.query or parts.fragment:
            raise ValueError(
                "url must not contain credentials, a query or a fragment"
            )
        if not str(dict(self.params).get("voice_id", "")).strip():
            raise ValueError("voice_id is required for Shisa TTS")

    def to_str(self, sensitive_handling: bool = True) -> str:
        if not sensitive_handling:
            return f"{self}"
        config = copy.deepcopy(self)
        params = dict(config.params)
        if params.get("api_key"):
            params["api_key"] = utils.encrypt(str(params["api_key"]))
        config.params = params
        headers = dict(config.headers)
        for name in list(headers):
            if name.lower() in {"authorization", "x-api-key"}:
                headers[name] = utils.encrypt(str(headers[name]))
        config.headers = headers
        config.url = redact_url(config.url) or ""
        return f"{config}"
