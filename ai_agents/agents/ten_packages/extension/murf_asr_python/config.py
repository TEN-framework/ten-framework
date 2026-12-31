from __future__ import annotations

import copy
from typing import Any

from pydantic import BaseModel, Field
from ten_ai_base.utils import encrypt


class MurfASRConfig(BaseModel):
    """Configuration for Murf Speech to Text realtime streaming."""

    api_key: str = ""
    url: str = "wss://in.api.murf.ai/v1/transcription/stream-input"
    model: str = "finch_indic_1.0"
    language: str = "auto"
    sample_rate: int = 16000
    channels: int = 1
    frame_duration_ms: int = 20
    commit_mode: str = "vad"
    text_formatting: bool = True
    diarize: bool = False
    bvc: bool = False
    mode: str = ""
    keyterms: list[str] = Field(default_factory=list)
    alpha: float = 0.5
    keepalive_interval_sec: float = 20.0
    finalize_timeout_sec: float = 5.0
    dump: bool = False
    dump_path: str = "/tmp"
    params: dict[str, Any] = Field(default_factory=dict)

    def update_params(self) -> None:
        values = dict(self.params)
        for field_name in (
            "api_key",
            "url",
            "model",
            "language",
            "sample_rate",
            "channels",
            "frame_duration_ms",
            "commit_mode",
            "text_formatting",
            "diarize",
            "bvc",
            "mode",
            "keyterms",
            "alpha",
            "keepalive_interval_sec",
            "finalize_timeout_sec",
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
        if self.model not in {"finch_indic_1.0", "finch_global_1.0"}:
            raise ValueError(
                "model must be finch_indic_1.0 or finch_global_1.0"
            )
        if self.sample_rate not in {
            8000,
            12000,
            16000,
            24000,
            32000,
            44100,
            48000,
        }:
            raise ValueError("unsupported sample_rate")
        if self.channels != 1:
            raise ValueError("Murf ASR currently requires mono audio")
        if not 20 <= self.frame_duration_ms <= 100:
            raise ValueError("frame_duration_ms must be between 20 and 100")
        if self.commit_mode not in {"vad", "manual"}:
            raise ValueError("commit_mode must be vad or manual")
        if not 0.0 <= self.alpha <= 1.0:
            raise ValueError("alpha must be between 0 and 1")
        if self.keepalive_interval_sec <= 0:
            raise ValueError("keepalive_interval_sec must be positive")
        if self.finalize_timeout_sec <= 0:
            raise ValueError("finalize_timeout_sec must be positive")
        if self.diarize and self.bvc:
            raise ValueError("diarize and bvc cannot both be enabled")

    def to_str(self, sensitive_handling: bool = True) -> str:
        config = copy.deepcopy(self).model_dump()
        if sensitive_handling and config.get("api_key"):
            config["api_key"] = encrypt(config["api_key"])
        return str(config)
