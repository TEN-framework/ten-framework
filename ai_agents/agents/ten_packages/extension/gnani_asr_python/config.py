from __future__ import annotations

import copy
from typing import Any

from pydantic import BaseModel, Field
from ten_ai_base.utils import encrypt


class GnaniASRConfig(BaseModel):
    """Configuration for Gnani Prisma realtime STT."""

    api_key: str = ""
    url: str = "wss://api.vachana.ai/stt/v3/stream"
    model: str = "prisma-v3.0"
    language_code: str = "en-IN"
    sample_rate: int = 16000
    output_format: str = "transcribe"
    idle_timeout_sec: int = 60
    vad_threshold: float = 0.7
    min_silence_ms: int = 500
    min_speech_ms: int = 100
    min_segment_ms: int = 120
    max_speech_sec: float | None = None
    min_energy_threshold: float = 0.012
    vad_min_volume: float = 0.0
    dump: bool = False
    dump_path: str = "/tmp"
    finalize_timeout_sec: float = 2.0
    realtime_pacing: bool = True
    params: dict[str, Any] = Field(default_factory=dict)

    def update_params(self) -> None:
        values = dict(self.params)
        for field_name in (
            "api_key",
            "url",
            "model",
            "language_code",
            "sample_rate",
            "output_format",
            "idle_timeout_sec",
            "vad_threshold",
            "min_silence_ms",
            "min_speech_ms",
            "min_segment_ms",
            "max_speech_sec",
            "min_energy_threshold",
            "vad_min_volume",
            "finalize_timeout_sec",
            "realtime_pacing",
        ):
            if field_name in values:
                setattr(self, field_name, values.pop(field_name))
        if "format" in values:
            if "output_format" not in self.params:
                self.output_format = values["format"]
            values.pop("format")
        self.params = values
        self.validate_config()

    def validate_config(self) -> None:
        if not self.api_key.strip():
            raise ValueError("api_key is required")
        if not self.url.startswith(("ws://", "wss://")):
            raise ValueError("url must use ws:// or wss://")
        if self.model not in {"prisma-v3.0", "prisma-v2.5"}:
            raise ValueError("model must be prisma-v3.0 or prisma-v2.5")
        if self.sample_rate not in {8000, 16000, 44100, 48000}:
            raise ValueError("sample_rate must be 8000, 16000, 44100 or 48000")
        if not self.language_code.strip():
            raise ValueError("language_code is required")
        if self.model == "prisma-v2.5" and (
            self.language_code == "indic-auto" or "," in self.language_code
        ):
            raise ValueError("prisma-v2.5 requires one explicit language_code")
        formats = {"verbatim", "transcribe"}
        if self.model == "prisma-v3.0":
            formats.update({"codemix", "transliterate"})
        if self.output_format not in formats:
            raise ValueError(
                "output_format must be one of " + ", ".join(sorted(formats))
            )
        if not 5 <= self.idle_timeout_sec <= 900:
            raise ValueError("idle_timeout_sec must be between 5 and 900")
        if not 0.0 <= self.vad_threshold <= 1.0:
            raise ValueError("vad_threshold must be between 0 and 1")
        if not 100 <= self.min_silence_ms <= 2000:
            raise ValueError("min_silence_ms must be between 100 and 2000")
        if not 50 <= self.min_speech_ms <= 2000:
            raise ValueError("min_speech_ms must be between 50 and 2000")
        if not 100 <= self.min_segment_ms <= 1000:
            raise ValueError("min_segment_ms must be between 100 and 1000")
        if self.max_speech_sec is not None and not (
            5.0 <= self.max_speech_sec <= 120.0
        ):
            raise ValueError("max_speech_sec must be between 5 and 120")
        if not 0.0 <= self.min_energy_threshold <= 1.0:
            raise ValueError("min_energy_threshold must be between 0 and 1")
        if not 0.0 <= self.vad_min_volume <= 1.0:
            raise ValueError("vad_min_volume must be between 0 and 1")
        if self.finalize_timeout_sec <= 0:
            raise ValueError("finalize_timeout_sec must be positive")

    def to_str(self, sensitive_handling: bool = True) -> str:
        config = copy.deepcopy(self).model_dump()
        if sensitive_handling and config.get("api_key"):
            config["api_key"] = encrypt(config["api_key"])
        return str(config)
