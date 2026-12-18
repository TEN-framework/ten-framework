#
# This file is part of TEN Framework, an open source project.
# Licensed under the Apache License, Version 2.0.
# See the LICENSE file for more information.
#
"""Configuration module for Spero ASR extension."""

from __future__ import annotations

import json
import math
from typing import Any
from urllib.parse import urlencode

from pydantic import BaseModel, Field
from ten_ai_base.utils import encrypt

from .const import (
    MAX_TURN_S_DEFAULT,
    MAX_TURN_S_MAX,
    MAX_TURN_S_MIN,
    PARTIAL_MS_DEFAULT,
    PARTIAL_MS_MAX,
    PARTIAL_MS_MIN,
    SPERO_DEFAULT_LANGUAGE,
    SPERO_DEFAULT_MODEL,
    SPERO_DEFAULT_TRANSCRIPTION_MODE,
    SPERO_DEFAULT_WS_URL,
    SPERO_SAMPLE_RATE,
    SPERO_SUPPORTED_MODELS,
    SPERO_TRANSCRIPTION_MODES,
    VAD_RMS_DEFAULT,
    VAD_RMS_MAX,
    VAD_RMS_MIN,
    VAD_SILENCE_MS_DEFAULT,
    VAD_SILENCE_MS_MAX,
    VAD_SILENCE_MS_MIN,
)

_SENSITIVE_SUBSTRINGS = (
    "key",
    "token",
    "secret",
    "signature",
    "password",
    "authorization",
)

_LANGUAGE_MAP = {
    "en": "en-US",
    "zh": "zh-CN",
    "ja": "ja-JP",
    "ko": "ko-KR",
    "de": "de-DE",
    "fr": "fr-FR",
    "ru": "ru-RU",
    "es": "es-ES",
    "pt": "pt-PT",
    "it": "it-IT",
    "hi": "hi-IN",
    "ar": "ar-AE",
}


def _is_sensitive_key(name: str) -> bool:
    lowered = name.lower()
    return any(token in lowered for token in _SENSITIVE_SUBSTRINGS)


def _coerce_bool(value: Any, default: bool) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in {"true", "1", "yes", "on"}:
            return True
        if normalized in {"false", "0", "no", "off"}:
            return False
    return default


def _normalize_ws_url(raw_url: str) -> str:
    url = (raw_url or SPERO_DEFAULT_WS_URL).strip().rstrip("/")
    if not url:
        return SPERO_DEFAULT_WS_URL
    if url.startswith("https://"):
        url = "wss://" + url[len("https://") :]
    elif url.startswith("http://"):
        url = "ws://" + url[len("http://") :]
    if url.endswith("/audio/stream"):
        return url
    return f"{url}/audio/stream"


SPERO_DEFAULT_PARAMS: dict[str, Any] = {
    "base_url": SPERO_DEFAULT_WS_URL,
    "model": SPERO_DEFAULT_MODEL,
    "language": SPERO_DEFAULT_LANGUAGE,
    "smart_format": True,
    "transcription_mode": SPERO_DEFAULT_TRANSCRIPTION_MODE,
    "vad_silence_ms": VAD_SILENCE_MS_DEFAULT,
    "partial_ms": PARTIAL_MS_DEFAULT,
    "vad_rms": VAD_RMS_DEFAULT,
    "max_turn_s": MAX_TURN_S_DEFAULT,
    "sample_rate": SPERO_SAMPLE_RATE,
    "zero_data_retention": False,
}


class SperoASRConfig(BaseModel):
    """Configuration for Spero streaming ASR extension."""

    dump: bool = False
    dump_path: str = "/tmp"
    finalize_timeout_ms: int = 2000
    headers: dict[str, Any] = Field(default_factory=dict)
    params: dict[str, Any] = Field(default_factory=dict)

    def apply_defaults(self) -> None:
        """Apply Spero defaults and normalize endpoint parameters."""
        params = dict(self.params) if isinstance(self.params, dict) else {}

        if "url" in params and "base_url" not in params:
            params["base_url"] = params.pop("url")
        else:
            params.pop("url", None)

        if "api_key" in params and isinstance(params["api_key"], str):
            params["api_key"] = params["api_key"].strip()

        for key, value in SPERO_DEFAULT_PARAMS.items():
            if key not in params or params[key] is None or params[key] == "":
                params[key] = value

        params["base_url"] = _normalize_ws_url(str(params["base_url"]))
        params["smart_format"] = _coerce_bool(params["smart_format"], True)
        params["zero_data_retention"] = _coerce_bool(
            params["zero_data_retention"], False
        )
        self.params = params

    def validate_config(self) -> None:
        """Validate Spero ASR configuration values against protocol bounds."""
        api_key = self.params.get("api_key", "")
        has_auth_header = any(
            k.lower() == "authorization" and str(v).strip()
            for k, v in self.headers.items()
        )
        if (
            not isinstance(api_key, str) or not api_key.strip()
        ) and not has_auth_header:
            raise ValueError("Spero API key is required")

        model = self.params.get("model")
        if model not in SPERO_SUPPORTED_MODELS:
            raise ValueError(
                f"Unsupported Spero STT model: {model!r}. "
                f"Expected one of {SPERO_SUPPORTED_MODELS}"
            )

        mode = self.params.get("transcription_mode")
        if mode not in SPERO_TRANSCRIPTION_MODES:
            raise ValueError(
                f"Unsupported transcription_mode: {mode!r}. "
                f"Expected one of {SPERO_TRANSCRIPTION_MODES}"
            )

        sample_rate = self.params.get("sample_rate")
        if (
            isinstance(sample_rate, bool)
            or not isinstance(sample_rate, int)
            or sample_rate != SPERO_SAMPLE_RATE
        ):
            raise ValueError(
                f"Unsupported sample_rate: {sample_rate!r}. "
                f"Spero streaming STT requires {SPERO_SAMPLE_RATE} Hz "
                "PCM16 mono"
            )

        language = self.params.get("language")
        if not isinstance(language, str) or not language.strip():
            raise ValueError("language must be a non-empty string or 'auto'")

        self._validate_int_range(
            "vad_silence_ms",
            self.params.get("vad_silence_ms"),
            VAD_SILENCE_MS_MIN,
            VAD_SILENCE_MS_MAX,
        )
        self._validate_int_range(
            "partial_ms",
            self.params.get("partial_ms"),
            PARTIAL_MS_MIN,
            PARTIAL_MS_MAX,
        )
        self._validate_float_range(
            "vad_rms",
            self.params.get("vad_rms"),
            VAD_RMS_MIN,
            VAD_RMS_MAX,
        )
        self._validate_float_range(
            "max_turn_s",
            self.params.get("max_turn_s"),
            MAX_TURN_S_MIN,
            MAX_TURN_S_MAX,
        )

    @staticmethod
    def _validate_int_range(name: str, value: Any, low: int, high: int) -> None:
        if isinstance(value, bool) or not isinstance(value, int):
            raise ValueError(
                f"{name} must be an integer between {low} and {high}"
            )
        if not low <= value <= high:
            raise ValueError(
                f"{name} must be between {low} and {high}, got {value}"
            )

    @staticmethod
    def _validate_float_range(
        name: str, value: Any, low: float, high: float
    ) -> None:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError(
                f"{name} must be a number between {low} and {high}"
            )
        val = float(value)
        if not math.isfinite(val) or not low <= val <= high:
            raise ValueError(
                f"{name} must be between {low} and {high}, got {value}"
            )

    def get_websocket_url(self) -> str:
        """Build Spero streaming STT WebSocket URL without credentials."""
        base_url = _normalize_ws_url(
            str(self.params.get("base_url", SPERO_DEFAULT_WS_URL))
        )
        query: dict[str, Any] = {
            "model": self.params.get("model", SPERO_DEFAULT_MODEL),
            "language": self.params.get("language", SPERO_DEFAULT_LANGUAGE),
            "smart_format": (
                "true"
                if _coerce_bool(self.params.get("smart_format", True), True)
                else "false"
            ),
            "transcription_mode": self.params.get(
                "transcription_mode", SPERO_DEFAULT_TRANSCRIPTION_MODE
            ),
            "vad_silence_ms": int(
                self.params.get("vad_silence_ms", VAD_SILENCE_MS_DEFAULT)
            ),
            "partial_ms": int(
                self.params.get("partial_ms", PARTIAL_MS_DEFAULT)
            ),
            "vad_rms": float(self.params.get("vad_rms", VAD_RMS_DEFAULT)),
            "max_turn_s": float(
                self.params.get("max_turn_s", MAX_TURN_S_DEFAULT)
            ),
        }
        return f"{base_url}?{urlencode(query)}"

    def get_headers(self) -> dict[str, str]:
        """Build WebSocket upgrade headers with Bearer authentication."""
        api_key = str(self.params.get("api_key", "") or "").strip()
        headers: dict[str, str] = {}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        if _coerce_bool(self.params.get("zero_data_retention", False), False):
            headers["X-Data-Retention"] = "zero"
        for key, value in self.headers.items():
            if value is not None:
                headers[str(key)] = str(value)
        return headers

    def to_json(self, sensitive_handling: bool = False) -> str:
        """Serialize configuration, optionally masking credentials."""
        config_dict = self.model_dump()
        if sensitive_handling:
            for section in ("params", "headers"):
                mapping = config_dict.get(section)
                if isinstance(mapping, dict):
                    for key, value in list(mapping.items()):
                        if value and _is_sensitive_key(key):
                            mapping[key] = encrypt(str(value))
        return json.dumps(config_dict)

    @property
    def normalized_language(self) -> str:
        """Return BCP-47 language tag for ASRResult when applicable."""
        language_code = str(
            (self.params or {}).get("language", SPERO_DEFAULT_LANGUAGE) or ""
        ).strip()
        return _LANGUAGE_MAP.get(language_code, language_code)
