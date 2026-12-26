#
# This file is part of TEN Framework, an open source project.
# Licensed under the Apache License, Version 2.0.
# See the LICENSE file for more information.
#
"""Configuration for the GMI Cloud TEN TTS extension."""

from __future__ import annotations

import copy
import json
import math
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from pydantic import Field
from ten_ai_base.tts2_http import AsyncTTS2HttpConfig

ALLOWED_SAMPLE_RATES = {8000, 16000, 24000, 32000, 44100, 48000}
RESERVED_PAYLOAD_KEYS = {
    "text",
    "data",
    "voice_id",
    "voice_uuid",
    "audio_encoding",
    "format",
    "output_format",
    "speed",
    "speaking_rate",
    "temperature",
    "timestamp_type",
}
SECRET_KEY_PARTS = (
    "api_key",
    "apikey",
    "api-key",
    "access_key",
    "auth",
    "bearer",
    "credential",
    "token",
    "secret",
    "password",
    "authorization",
    "session",
)
KNOWN_PARAMS = {
    "api_key",
    "base_url",
    "extra_payload",
    "model",
    "poll_attempts",
    "poll_interval_secs",
    "sample_rate",
    "speed",
    "temperature",
    "timeout_secs",
    "timestamp_type",
    "voice",
}


class GmicloudTTSConfig(AsyncTTS2HttpConfig):
    """GMI Cloud TTS configuration stored in TEN property params."""

    dump: bool = Field(
        default=False, description="Dump synthesized PCM for debugging"
    )
    dump_path: str = Field(
        default_factory=lambda: str(
            Path(__file__).parent / "gmicloud_tts_in.pcm"
        ),
        description="PCM dump path",
    )
    params: dict[str, Any] = Field(
        default_factory=dict, description="GMI Cloud TTS params"
    )

    def update_params(self) -> None:
        """Apply GMI Cloud defaults without replacing caller values."""
        defaults: dict[str, Any] = {
            "model": "inworld-tts-2",
            "sample_rate": 48000,
            "speed": 1.0,
            "base_url": "https://console.gmicloud.ai",
            "poll_interval_secs": 2.0,
            "poll_attempts": 90,
            "timeout_secs": 60.0,
            "extra_payload": {},
        }
        for key, value in defaults.items():
            self.params.setdefault(key, copy.deepcopy(value))

    def validate(self) -> None:
        """Reject config that cannot produce one valid GMI request."""
        self.update_params()
        params = self.params
        unknown = set(params) - KNOWN_PARAMS
        if unknown:
            raise ValueError("unknown params: " + ", ".join(sorted(unknown)))
        for key in ("api_key", "model", "voice", "timestamp_type", "base_url"):
            if isinstance(params.get(key), str):
                params[key] = params[key].strip()
        api_key = params.get("api_key")
        if (
            not isinstance(api_key, str)
            or not api_key.strip()
            or any(char.isspace() for char in api_key)
        ):
            raise ValueError("params.api_key is required for GMI Cloud TTS")
        model = params.get("model")
        if not isinstance(model, str) or not model.strip():
            raise ValueError("params.model is required for GMI Cloud TTS")
        voice = params.get("voice")
        if voice is not None and (
            not isinstance(voice, str) or not voice.strip()
        ):
            raise ValueError("params.voice must be a non-empty string when set")
        if model.lower().startswith("chatterbox") and not voice:
            raise ValueError(
                "Chatterbox models require params.voice to contain a Resemble "
                "voice UUID"
            )
        sample_rate = params.get("sample_rate")
        if (
            isinstance(sample_rate, bool)
            or not isinstance(sample_rate, int)
            or sample_rate not in ALLOWED_SAMPLE_RATES
        ):
            raise ValueError(
                "params.sample_rate must be one of 8000, 16000, 24000, 32000, "
                "44100, 48000"
            )
        speed = params.get("speed")
        if (
            isinstance(speed, bool)
            or not isinstance(speed, (int, float))
            or not math.isfinite(float(speed))
            or not 0.25 <= float(speed) <= 4.0
            or (
                model.lower().startswith("minimax-tts")
                and not 0.5 <= float(speed) <= 2.0
            )
        ):
            raise ValueError(
                "params.speed must be 0.25 to 4.0, or 0.5 to 2.0 for MiniMax"
            )
        temperature = params.get("temperature")
        if temperature is not None and (
            isinstance(temperature, bool)
            or not isinstance(temperature, (int, float))
            or not math.isfinite(float(temperature))
            or not 0.0 <= float(temperature) <= 2.0
        ):
            raise ValueError(
                "params.temperature must be from 0.0 to 2.0 when set"
            )
        timestamp_type = params.get("timestamp_type")
        if timestamp_type is not None and (
            not isinstance(timestamp_type, str) or not timestamp_type.strip()
        ):
            raise ValueError(
                "params.timestamp_type must be a non-empty string when set"
            )
        if timestamp_type is not None and timestamp_type not in (
            "WORD",
            "CHARACTER",
        ):
            raise ValueError("params.timestamp_type must be WORD or CHARACTER")
        base_url = params.get("base_url")
        parsed = urlparse(base_url) if isinstance(base_url, str) else None
        if (
            parsed is None
            or parsed.scheme != "https"
            or not parsed.netloc
            or parsed.username
            or parsed.password
            or parsed.query
            or parsed.fragment
            or parsed.path not in ("", "/")
            or parsed.hostname != "console.gmicloud.ai"
            or parsed.port not in (None, 443)
        ):
            raise ValueError(
                "params.base_url must be https://console.gmicloud.ai"
            )
        poll_interval = params.get("poll_interval_secs")
        if (
            isinstance(poll_interval, bool)
            or not isinstance(poll_interval, (int, float))
            or not math.isfinite(float(poll_interval))
            or not 0 < float(poll_interval) <= 60
        ):
            raise ValueError("params.poll_interval_secs must be in (0, 60]")
        poll_attempts = params.get("poll_attempts")
        if (
            isinstance(poll_attempts, bool)
            or not isinstance(poll_attempts, int)
            or not 1 <= poll_attempts <= 1000
        ):
            raise ValueError(
                "params.poll_attempts must be an integer from 1 to 1000"
            )
        timeout_secs = params.get("timeout_secs")
        if (
            isinstance(timeout_secs, bool)
            or not isinstance(timeout_secs, (int, float))
            or not math.isfinite(float(timeout_secs))
            or not 0 < float(timeout_secs) <= 600
        ):
            raise ValueError(
                "params.timeout_secs must be greater than 0 and at most 600"
            )
        extra_payload = params.get("extra_payload")
        if not isinstance(extra_payload, dict):
            raise ValueError("params.extra_payload must be an object")
        try:
            json.dumps(extra_payload, allow_nan=False)
        except (TypeError, ValueError) as error:
            raise ValueError(
                "params.extra_payload must be JSON serialisable"
            ) from error
        reserved = {
            str(key).strip().lower() for key in extra_payload
        }.intersection(RESERVED_PAYLOAD_KEYS)
        if reserved:
            raise ValueError(
                "params.extra_payload must not override reserved fields: "
                + ", ".join(sorted(reserved))
            )

    def to_str(self, sensitive_handling: bool = True) -> str:
        """Return config text with the API key masked by default."""
        if not sensitive_handling:
            return f"{self}"
        config = copy.deepcopy(self)

        def redact(value: Any) -> Any:
            if isinstance(value, dict):
                return {
                    key: (
                        "***"
                        if any(
                            part in str(key).lower()
                            for part in SECRET_KEY_PARTS
                        )
                        else redact(item)
                    )
                    for key, item in value.items()
                }
            if isinstance(value, (list, tuple, set)):
                return [redact(item) for item in value]
            return value

        config.params = redact(config.params)
        if config.params.get("api_key"):
            config.params["api_key"] = "***"
        return f"{config}"
