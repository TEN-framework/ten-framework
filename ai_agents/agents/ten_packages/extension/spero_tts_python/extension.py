#
# This file is part of TEN Framework, an open source project.
# Licensed under the Apache License, Version 2.0.
# See the LICENSE file for more information.
#
"""Spero TTS extension for TEN Framework."""

from __future__ import annotations

from ten_ai_base.tts2_http import (
    AsyncTTS2HttpClient,
    AsyncTTS2HttpConfig,
    AsyncTTS2HttpExtension,
)
from ten_runtime import AsyncTenEnv

from .config import SPERO_STREAMING_SAMPLE_RATE, SperoTTSConfig
from .spero_tts import SperoTTSClient


class SperoTTSExtension(AsyncTTS2HttpExtension):
    """TEN TTS2 HTTP extension backed by Spero ``/v1/audio/speech``."""

    def __init__(self, name: str) -> None:
        super().__init__(name)
        self.config: SperoTTSConfig | None = None
        self.client: SperoTTSClient | None = None

    async def create_config(self, config_json_str: str) -> AsyncTTS2HttpConfig:
        """Create and normalize Spero TTS configuration from JSON."""
        config = SperoTTSConfig.model_validate_json(config_json_str)
        config.update_params()
        return config

    async def create_client(
        self, config: AsyncTTS2HttpConfig, ten_env: AsyncTenEnv
    ) -> AsyncTTS2HttpClient:
        """Create Spero TTS HTTP client."""
        return SperoTTSClient(
            config=config,  # type: ignore[arg-type]
            ten_env=ten_env,
        )

    def vendor(self) -> str:
        """Return vendor name."""
        return "spero"

    def vendor_metadata(self) -> dict:
        """Return non-sensitive vendor metadata for telemetry."""
        if self.config is None:
            return {}
        return {
            "url": self.config.url or "",
            "model": self.config.params.get("model", ""),
            "voice": self.config.params.get("voice", ""),
        }

    def synthesize_audio_sample_rate(self) -> int:
        """Return synthesized audio sample rate in Hz."""
        if self.config is not None:
            return self.config.get_sample_rate()
        return SPERO_STREAMING_SAMPLE_RATE
