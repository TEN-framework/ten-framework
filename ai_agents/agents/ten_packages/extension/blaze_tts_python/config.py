#
# This file is part of TEN Framework, an open source project.
# Licensed under the Apache License, Version 2.0.
# See the LICENSE file for more information.
#
"""Configuration for the Blaze realtime speech WebSocket."""

from __future__ import annotations

from typing import Any
from urllib.parse import urlencode, urlsplit, urlunsplit

from pydantic import BaseModel, PrivateAttr

DEFAULT_URL = "wss://api.blaze.vn/v1/audio/speech/realtime"
REALTIME_PATH = "/v1/audio/speech/realtime"
DEFAULT_MODEL = "blaze-tts-2-realtime"
DEFAULT_VOICE = "HN-Nam-2-BL"
DEFAULT_LANGUAGE = "vi"
DEFAULT_SAMPLE_RATE = 24000
SAMPLE_RATES = frozenset({8000, 16000, 22050, 24000, 44100, 48000})
MIN_SPEED = 0.5
MAX_SPEED = 2.0

# Keys the extension consumes; every other params key is passed to Blaze as
# a query parameter, so new Blaze options work unchanged. `vendor` is a
# selector some hosts add to params; it is not a Blaze option.
_CONSUMED = frozenset(
    {
        "vendor",
        "headers",
        "api_key",
        "url",
        "base_url",
        "model",
        "voice",
        "language",
        "sample_rate",
        "speed",
        "response_format",
        "mode",
    }
)


def normalize_language(value: Any) -> str:
    """vi-VN, VI and vi_VN all become the Blaze code vi."""
    if not isinstance(value, str) or not value.strip():
        raise ValueError("params.language must be a non-empty string")
    return value.strip().replace("_", "-").split("-")[0].lower()


def resolve_url(params: dict[str, Any], fallback: str = "") -> str:
    """params.url wins over params.base_url, then the top-level url, then
    Blaze."""
    url = params.get("url")
    if url is None or url == "":
        base = params.get("base_url")
        if base is None or base == "":
            return _checked(fallback) if fallback else DEFAULT_URL
        if not isinstance(base, str):
            raise ValueError("params.base_url must be a string")
        parts = urlsplit(base.strip())
        url = urlunsplit(
            (
                parts.scheme,
                parts.netloc,
                parts.path.rstrip("/") + REALTIME_PATH,
                "",
                "",
            )
        )
    if not isinstance(url, str):
        raise ValueError("params.url must be a string")
    return _checked(url)


def _checked(url: str) -> str:
    parts = urlsplit(url.strip())
    scheme = {"https": "wss", "http": "ws"}.get(parts.scheme, parts.scheme)
    if scheme not in ("ws", "wss") or not parts.hostname:
        raise ValueError("params.url must be a ws(s) or http(s) URL")
    if parts.username or parts.password:
        raise ValueError("params.url must not carry credentials")
    if parts.query or parts.fragment:
        raise ValueError("params.url must not carry a query or fragment")
    _ = parts.port  # raises ValueError for a malformed port
    return urlunsplit((scheme, parts.netloc, parts.path, "", ""))


def _string(params: dict[str, Any], key: str, default: str) -> str:
    value = params.get(key, default)
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"params.{key} must be a non-empty string")
    return value.strip()


def _string_map(value: Any, name: str) -> dict[str, str]:
    if value is None:
        return {}
    if not isinstance(value, dict) or not all(
        isinstance(k, str) and isinstance(v, str) for k, v in value.items()
    ):
        raise ValueError(f"{name} must map strings to strings")
    return dict(value)


class BlazeTTSConfig(BaseModel):
    """Extension properties. Vendor options live in params."""

    dump: bool = False
    dump_path: str = "/tmp"
    # Longest wait for the next Blaze event once text is flushed.
    response_timeout_ms: int = 10000
    reconnect_delay_ms: int = 500
    params: dict[str, Any] = {}

    # Host-level endpoint and headers; params.url and params.headers win.
    url: str = ""
    # Checked in update_params, whose error names the field but never a value.
    headers: dict[str, Any] = {}

    # Resolved by update_params().
    api_key: str = ""
    model: str = DEFAULT_MODEL
    voice: str = DEFAULT_VOICE
    language: str = DEFAULT_LANGUAGE
    sample_rate: int = DEFAULT_SAMPLE_RATE
    speed: float | None = None
    extra_query: dict[str, str] = {}
    _custom_headers: dict[str, str] = PrivateAttr(default_factory=dict)

    def update_params(self) -> None:
        """Validate params and resolve the connection settings, or raise."""
        params = self.params
        if not isinstance(params, dict):
            raise ValueError("params must be an object")
        key = params.get("api_key")
        self.api_key = key.strip() if isinstance(key, str) else ""
        if not self.api_key:
            raise ValueError("params.api_key is required")
        self.url = resolve_url(params, self.url or "")
        self._custom_headers = {
            **_string_map(self.headers, "headers"),
            **_string_map(params.get("headers"), "params.headers"),
        }
        self.model = _string(params, "model", DEFAULT_MODEL)
        self.voice = _string(params, "voice", DEFAULT_VOICE)
        self.language = normalize_language(
            params.get("language", DEFAULT_LANGUAGE)
        )
        rate = params.get("sample_rate", DEFAULT_SAMPLE_RATE)
        if isinstance(rate, bool) or rate not in SAMPLE_RATES:
            raise ValueError(
                "params.sample_rate must be one of "
                f"{', '.join(str(r) for r in sorted(SAMPLE_RATES))}"
            )
        self.sample_rate = int(rate)
        speed = params.get("speed")
        if speed is not None:
            if isinstance(speed, bool) or not isinstance(speed, (int, float)):
                raise ValueError("params.speed must be a number")
            if not MIN_SPEED <= speed <= MAX_SPEED:
                raise ValueError(
                    f"params.speed must be between {MIN_SPEED} and {MAX_SPEED}"
                )
            self.speed = float(speed)
        response_format = params.get("response_format", "pcm")
        if response_format != "pcm":
            raise ValueError("params.response_format must be pcm")
        if self.response_timeout_ms <= 0:
            raise ValueError("response_timeout_ms must be positive")
        self.extra_query = {}
        for name, value in params.items():
            if name in _CONSUMED or value is None:
                continue
            if isinstance(value, bool):
                value = "true" if value else "false"
            if not isinstance(value, (str, int, float)):
                raise ValueError(f"params.{name} must be a string or number")
            self.extra_query[name] = str(value)

    def request_headers(self) -> dict[str, str]:
        """Custom headers, with the protocol's Authorization always winning."""
        headers = {
            k: v
            for k, v in self._custom_headers.items()
            if k.lower() != "authorization"
        }
        headers["Authorization"] = f"Bearer {self.api_key}"
        return headers

    def full_url(self) -> str:
        query: dict[str, str] = {
            **self.extra_query,
            "model": self.model,
            "voice": self.voice,
            "language": self.language,
            "response_format": "pcm",
            "sample_rate": str(self.sample_rate),
            # Blaze speaks each sentence as soon as it is complete.
            "mode": "stream",
        }
        if self.speed is not None:
            query["speed"] = f"{self.speed:g}"
        return f"{self.url}?{urlencode(query)}"

    def safe_summary(self) -> str:
        """The resolved settings, without the API key."""
        return (
            f"url={self.url}, model={self.model}, voice={self.voice}, "
            f"language={self.language}, sample_rate={self.sample_rate}, "
            f"speed={self.speed}, extra_query={sorted(self.extra_query)}, "
            f"header_names={sorted(self._custom_headers)}, "
            f"dump={self.dump}, response_timeout_ms={self.response_timeout_ms}"
        )
