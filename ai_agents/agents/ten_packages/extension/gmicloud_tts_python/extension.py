#
# This file is part of TEN Framework, an open source project.
# Licensed under the Apache License, Version 2.0.
# See the LICENSE file for more information.
#
"""GMI Cloud TTS extension for TEN Framework."""

from ten_ai_base.tts2_http import (
    AsyncTTS2HttpClient,
    AsyncTTS2HttpConfig,
    AsyncTTS2HttpExtension,
)
from ten_runtime import AsyncTenEnv

from .config import GmicloudTTSConfig
from .gmicloud_tts import GmicloudTTSClient


class GmicloudTTSExtension(AsyncTTS2HttpExtension):
    """TEN HTTP TTS extension backed by GMI Cloud's request queue."""

    def __init__(self, name: str) -> None:
        super().__init__(name)
        self.config: GmicloudTTSConfig | None = None
        self.client: GmicloudTTSClient | None = None

    async def create_config(self, config_json_str: str) -> AsyncTTS2HttpConfig:
        """Create and validate GMI Cloud config from TEN property JSON."""
        config = GmicloudTTSConfig.model_validate_json(config_json_str)
        config.validate()
        self.config = config
        return config

    async def create_client(
        self, config: AsyncTTS2HttpConfig, ten_env: AsyncTenEnv
    ) -> AsyncTTS2HttpClient:
        """Create the GMI Cloud request-queue client."""
        if not isinstance(config, GmicloudTTSConfig):
            raise TypeError("GmicloudTTSClient requires GmicloudTTSConfig")
        self.config = config
        self.client = GmicloudTTSClient(config=config, ten_env=ten_env)
        return self.client

    def vendor(self) -> str:
        """Return the TEN vendor name."""
        return "gmicloud"

    def synthesize_audio_sample_rate(self) -> int:
        """Return the configured mono PCM sample rate."""
        if self.config is None:
            return 48000
        return int(self.config.params.get("sample_rate", 48000))
