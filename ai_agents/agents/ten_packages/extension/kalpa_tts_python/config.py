#
# This file is part of TEN Framework, an open source project.
# Licensed under the Apache License, Version 2.0.
# See the LICENSE file for more information.
#
from typing import Any

from pydantic import BaseModel, Field, PrivateAttr
from websockets.exceptions import InvalidURI
from websockets.uri import parse_uri

from ten_ai_base import utils

DEFAULT_BASE_URL = "wss://api.kalpalabs.ai"
DEFAULT_MODEL = "kalpa-tts-1"
DEFAULT_VOICE_ID = "18c26f49-9f9c-400c-bec9-7467f28e1db5"  # Arjun
DEFAULT_SAMPLE_RATE = 24000
SAMPLE_RATES = (8000, 16000, 22050, 24000, 32000, 44100, 48000)


class KalpaTTSConfig(BaseModel, strict=True, validate_assignment=True):
    api_key: str = ""
    voice_id: str = DEFAULT_VOICE_ID
    model: str = DEFAULT_MODEL
    sample_rate: int = DEFAULT_SAMPLE_RATE
    chunk_length_schedule: list[int] | None = None
    sentence_spacing: bool = True
    dump: bool = False
    dump_path: str = "/tmp"
    params: dict[str, Any] = Field(default_factory=dict)
    _base_url: str = PrivateAttr(default=DEFAULT_BASE_URL)

    def update_params(self) -> None:
        """Extract connection settings before logging and validation."""
        params = self.params
        self._base_url = str(params.pop("base_url", None) or DEFAULT_BASE_URL)
        self.api_key = str(params.pop("api_key", self.api_key) or "")
        self.voice_id = str(params.pop("voice_id", None) or self.voice_id)
        self.model = str(params.pop("model", None) or self.model)
        self.sample_rate = params.pop("sample_rate", self.sample_rate)
        for name in (
            "url",
            "output_format",
            "generation_config",
            "type",
            "text",
            "flush",
        ):
            params.pop(name, None)

    def check(self) -> None:
        if not self.api_key:
            raise ValueError("Required parameter 'api_key' is missing.")
        if not self.voice_id:
            raise ValueError("Required parameter 'voice_id' is missing.")
        if self.sample_rate not in SAMPLE_RATES:
            raise ValueError(f"'sample_rate' must be one of {SAMPLE_RATES}.")
        schedule = self.params.pop(
            "chunk_length_schedule", self.chunk_length_schedule
        )
        if schedule is not None and (
            not isinstance(schedule, list)
            or len(schedule) > 10
            or not all(type(n) is int and 50 <= n <= 2000 for n in schedule)
        ):
            raise ValueError(
                "'chunk_length_schedule' must be a list of up to 10 integers from 50 to 2000."
            )
        self.chunk_length_schedule = schedule
        try:
            base = parse_uri(self._base_url)
            valid = base.username is None and not base.query
        except (ValueError, InvalidURI):
            valid = False
        if not valid:
            raise ValueError(
                "The endpoint 'base_url' must be a ws:// or wss:// base address."
            )

    @property
    def websocket_url(self) -> str:
        return f"{self._base_url.rstrip('/')}/v1/tts/{self.voice_id}/stream"

    def to_str(self, sensitive_handling: bool = True) -> str:
        if not sensitive_handling:
            return str(self)
        config = self.model_copy()
        if config.api_key:
            config.api_key = utils.encrypt(config.api_key)
        config.params = utils.redact_json(config.params)
        return str(config)
