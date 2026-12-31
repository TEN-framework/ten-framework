from __future__ import annotations

import copy
from typing import Any

from pydantic import BaseModel, Field
from ten_ai_base.utils import encrypt


class GnaniTTSConfig(BaseModel):
    """Configuration for Gnani Timbre realtime TTS."""

    api_key: str = ""
    url: str = "wss://api.vachana.ai/api/v1/tts"
    model: str = "timbre-v3.0"
    voice: str = "Shivani"
    language: str = "en-IN"
    sample_rate: int = 24000
    channels: int = 1
    sample_width: int = 2
    speed: float = 1.0
    container: str = "raw"
    encoding: str = "pcm_s16le"
    dump: bool = False
    dump_path: str = "/tmp"
    params: dict[str, Any] = Field(default_factory=dict)

    def update_params(self) -> None:
        values = dict(self.params)
        for field_name in (
            "api_key",
            "url",
            "model",
            "voice",
            "language",
            "sample_rate",
            "channels",
            "sample_width",
            "speed",
            "container",
            "encoding",
        ):
            if field_name in values:
                setattr(self, field_name, values.pop(field_name))
        self.params = values
        self.validate_config()

    def validate_config(self) -> None:
        if not self.api_key.strip():
            raise ValueError("api_key is required")
        if not self.url.startswith(("ws://", "wss://")):
            raise ValueError("url must use ws:// or wss://")
        if self.model not in {"timbre-v3.0", "timbre-v2.5"}:
            raise ValueError("model must be timbre-v3.0 or timbre-v2.5")
        if not self.voice.strip():
            raise ValueError("voice is required")
        if not self.language.strip():
            raise ValueError("language is required")
        if self.sample_rate not in {8000, 16000, 22050, 24000, 44100, 48000}:
            raise ValueError("unsupported sample_rate")
        if self.channels != 1:
            raise ValueError("TEN Gnani TTS output must be mono")
        if self.sample_width != 2:
            raise ValueError("TEN Gnani TTS output must be PCM16")
        speed_min, speed_max = (
            (0.85, 1.15) if self.model == "timbre-v2.5" else (0.8, 1.2)
        )
        if not speed_min <= self.speed <= speed_max:
            raise ValueError(
                f"speed must be between {speed_min} and {speed_max}"
            )
        if self.container != "raw":
            raise ValueError("container must be raw so TEN receives PCM16")
        if self.encoding not in {"linear_pcm", "pcm_s16le"}:
            raise ValueError("encoding must be linear_pcm or pcm_s16le")

    def to_str(self, sensitive_handling: bool = True) -> str:
        config = copy.deepcopy(self).model_dump()
        if sensitive_handling and config.get("api_key"):
            config["api_key"] = encrypt(config["api_key"])
        return str(config)
