#
# This file is part of TEN Framework, an open source project.
# Licensed under the Apache License, Version 2.0.
# See the LICENSE file for more information.
#
"""
Yoob TTS Extension

Text-to-speech with the Yoob speech API, streamed as 48 kHz PCM over HTTP.
"""

from ten_ai_base.tts2_http import (
    AsyncTTS2HttpExtension,
    AsyncTTS2HttpConfig,
    AsyncTTS2HttpClient,
)
from ten_runtime import AsyncTenEnv

from .config import YoobTTSConfig, YOOB_SAMPLE_RATE
from .yoob_tts import YoobTTSClient


class YoobTTSExtension(AsyncTTS2HttpExtension):
    def __init__(self, name: str) -> None:
        super().__init__(name)
        self.config: YoobTTSConfig = None
        self.client: YoobTTSClient = None

    async def create_config(self, config_json_str: str) -> AsyncTTS2HttpConfig:
        return YoobTTSConfig.model_validate_json(config_json_str)

    async def create_client(
        self, config: AsyncTTS2HttpConfig, ten_env: AsyncTenEnv
    ) -> AsyncTTS2HttpClient:
        return YoobTTSClient(config=config, ten_env=ten_env)

    def vendor(self) -> str:
        return "yoob"

    def synthesize_audio_sample_rate(self) -> int:
        # The API always returns 48 kHz mono PCM.
        return YOOB_SAMPLE_RATE
