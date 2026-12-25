#
# This file is part of TEN Framework, an open source project.
# Licensed under the Apache License, Version 2.0.
# See the LICENSE file for more information.
#
"""Configuration module for Spero TTS extension."""

from __future__ import annotations

import copy
import math
from pathlib import Path
from typing import Any

from pydantic import Field
from ten_ai_base import utils
from ten_ai_base.tts2_http import AsyncTTS2HttpConfig

SPERO_DEFAULT_BASE_URL = "https://api.spero.audio/v1"
SPERO_DEFAULT_MODEL = "spero-v1"
SPERO_SUPPORTED_MODELS = ("spero-v1",)
SPERO_DEFAULT_VOICE = "spero-f1"
SPERO_SUPPORTED_VOICES = ("spero-f1", "spero-m1")

SPERO_STREAMING_FORMATS = ("pcm", "wav")
SPERO_FILE_FORMATS = ("mp3", "wav", "flac", "opus", "pcm", "ulaw")
SPERO_STREAMING_SAMPLE_RATE = 24000
SPERO_FILE_SAMPLE_RATES = (8000, 16000, 24000)
SPERO_MIN_SPEED = 0.9
SPERO_MAX_SPEED = 1.1
SPERO_STREAMING_MAX_CHARS = 600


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


def _resolve_speech_url(base_url: str) -> str:
    cleaned = (base_url or SPERO_DEFAULT_BASE_URL).strip().rstrip("/")
    if not cleaned:
        cleaned = SPERO_DEFAULT_BASE_URL
    if cleaned.endswith("/audio/speech"):
        return cleaned
    return f"{cleaned}/audio/speech"


class SperoTTSConfig(AsyncTTS2HttpConfig):
    """Configuration for Spero HTTP streaming TTS extension."""

    dump: bool = Field(default=False, description="Spero TTS dump")
    dump_path: str = Field(
        default_factory=lambda: str(Path(__file__).parent / "spero_tts_in.pcm"),
        description="Spero TTS dump path",
    )
    url: str | None = Field(
        default=None,
        description=(
            "Direct speech endpoint URL (takes precedence over base_url)"
        ),
    )
    zero_data_retention: bool = Field(
        default=False,
        description="Send X-Data-Retention: zero header",
    )
    headers: dict[str, Any] = Field(
        default_factory=dict, description="Spero TTS HTTP headers"
    )
    params: dict[str, Any] = Field(
        default_factory=dict, description="Spero TTS request params"
    )

    def update_params(self) -> None:
        """Normalize params and resolve endpoint URL idempotently."""
        params = dict(self.params) if isinstance(self.params, dict) else {}

        if not params.get("model"):
            params["model"] = SPERO_DEFAULT_MODEL
        if not params.get("voice"):
            params["voice"] = SPERO_DEFAULT_VOICE

        if "api_key" in params:
            if isinstance(params["api_key"], str):
                params["api_key"] = params["api_key"].strip()
            else:
                params["api_key"] = ""

        params.pop("input", None)

        stream = _coerce_bool(params.get("stream", True), True)
        params["stream"] = stream

        if not params.get("response_format"):
            params["response_format"] = "pcm"

        if "zero_data_retention" in params:
            zdr = params.pop("zero_data_retention")
            self.zero_data_retention = _coerce_bool(zdr, False)

        # Spero streaming mode returns fixed 24 kHz PCM16/WAV and rejects
        # speed and sample_rate in the request body.
        if stream:
            params.pop("speed", None)
            params.pop("sample_rate", None)

        param_url = params.pop("url", None)
        base_url = params.pop("base_url", None)
        if isinstance(param_url, str) and param_url.strip():
            self.url = param_url.strip()
        elif isinstance(base_url, str) and base_url.strip():
            if not self.url:
                self.url = _resolve_speech_url(base_url)
        elif not isinstance(self.url, str) or not self.url.strip():
            self.url = _resolve_speech_url(SPERO_DEFAULT_BASE_URL)

        self.params = params

    def validate(self) -> None:
        """Validate Spero TTS configuration against protocol constraints."""
        if not isinstance(self.url, str) or not self.url.strip():
            raise ValueError("URL is required for Spero TTS")

        api_key = self.params.get("api_key", "")
        has_api_key = isinstance(api_key, str) and bool(api_key.strip())
        has_auth_header = any(
            k.lower() == "authorization" and str(v).strip()
            for k, v in self.headers.items()
        )
        if not has_api_key and not has_auth_header:
            raise ValueError(
                "API key or Authorization header is required for Spero TTS"
            )

        model = self.params.get("model")
        if model not in SPERO_SUPPORTED_MODELS:
            raise ValueError(
                f"Unsupported Spero TTS model: {model!r}. "
                f"Expected one of {SPERO_SUPPORTED_MODELS}"
            )

        voice = self.params.get("voice")
        if voice not in SPERO_SUPPORTED_VOICES:
            raise ValueError(
                f"Unsupported Spero TTS voice: {voice!r}. "
                f"Expected one of {SPERO_SUPPORTED_VOICES}"
            )

        stream = _coerce_bool(self.params.get("stream", True), True)
        response_format = self.params.get("response_format", "pcm")
        if stream:
            if response_format not in SPERO_STREAMING_FORMATS:
                raise ValueError(
                    f"Unsupported streaming response_format: "
                    f"{response_format!r}. "
                    f"Expected one of {SPERO_STREAMING_FORMATS}"
                )
        else:
            if response_format not in SPERO_FILE_FORMATS:
                raise ValueError(
                    f"Unsupported response_format: {response_format!r}. "
                    f"Expected one of {SPERO_FILE_FORMATS}"
                )
            if "speed" in self.params:
                speed = self.params["speed"]
                if isinstance(speed, bool) or not isinstance(
                    speed, (int, float)
                ):
                    raise ValueError(
                        f"speed must be between {SPERO_MIN_SPEED} "
                        f"and {SPERO_MAX_SPEED}"
                    )
                speed_f = float(speed)
                if (
                    not math.isfinite(speed_f)
                    or not SPERO_MIN_SPEED <= speed_f <= SPERO_MAX_SPEED
                ):
                    raise ValueError(
                        f"speed must be between {SPERO_MIN_SPEED} "
                        f"and {SPERO_MAX_SPEED}, got {speed}"
                    )
            if "sample_rate" in self.params:
                sample_rate = self.params["sample_rate"]
                if (
                    isinstance(sample_rate, bool)
                    or not isinstance(sample_rate, int)
                    or sample_rate not in SPERO_FILE_SAMPLE_RATES
                ):
                    raise ValueError(
                        f"sample_rate must be one of "
                        f"{SPERO_FILE_SAMPLE_RATES}, got {sample_rate!r}"
                    )

    def get_sample_rate(self) -> int:
        """Return output PCM sample rate."""
        if _coerce_bool(self.params.get("stream", True), True):
            return SPERO_STREAMING_SAMPLE_RATE
        sample_rate = self.params.get(
            "sample_rate", SPERO_STREAMING_SAMPLE_RATE
        )
        if isinstance(sample_rate, int) and not isinstance(sample_rate, bool):
            return sample_rate
        return SPERO_STREAMING_SAMPLE_RATE

    def to_str(self, sensitive_handling: bool = True) -> str:
        """Convert config to string, masking API keys and auth headers."""
        if not sensitive_handling:
            return f"{self}"

        config = copy.deepcopy(self)
        if config.params and config.params.get("api_key"):
            config.params["api_key"] = utils.encrypt(config.params["api_key"])
        for header_key in list(config.headers.keys()):
            if (
                header_key.lower() == "authorization"
                and config.headers[header_key]
            ):
                config.headers[header_key] = utils.encrypt(
                    str(config.headers[header_key])
                )
        return f"{config}"
