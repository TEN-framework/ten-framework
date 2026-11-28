import copy
import re
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from pydantic import BaseModel, ConfigDict, Field, field_validator

from .const import (
    DEFAULT_PIPELINE,
    DEFAULT_TOKEN_URL,
    DEFAULT_WEBSOCKET_URL,
    FINALIZE_MODE,
    OFFICIAL_CHUNK_SIZE_BYTES,
    PIPELINE_LANGUAGES,
)


class YatingASRConfig(BaseModel):
    model_config = ConfigDict(validate_assignment=True)

    dump: bool = False
    dump_path: str = str(Path("/tmp") / "yating_asr_input.pcm")
    url: str = DEFAULT_WEBSOCKET_URL
    params: dict[str, Any] = Field(default_factory=dict)

    api_key: str = ""
    token_url: str = DEFAULT_TOKEN_URL
    pipeline: str = DEFAULT_PIPELINE
    language: str = ""
    s3_cus_model_key: str = ""
    chunk_size_bytes: int = OFFICIAL_CHUNK_SIZE_BYTES
    finalize_mode: str = FINALIZE_MODE
    connect_timeout_ms: int = 10_000
    finalize_timeout_ms: int = 15_000
    reconnect_initial_delay_ms: int = 500
    reconnect_max_delay_ms: int = 10_000
    max_reconnect_attempts: int = 2
    audio_buffer_byte_limit: int = 10 * 1024 * 1024

    @field_validator(
        "chunk_size_bytes",
        "connect_timeout_ms",
        "finalize_timeout_ms",
        "reconnect_initial_delay_ms",
        "reconnect_max_delay_ms",
        "audio_buffer_byte_limit",
    )
    @classmethod
    def validate_positive_integer(cls, value: int) -> int:
        if value <= 0:
            raise ValueError("must be greater than zero")
        return value

    @field_validator("max_reconnect_attempts")
    @classmethod
    def validate_nonnegative_integer(cls, value: int) -> int:
        if value < 0:
            raise ValueError("must not be negative")
        return value

    def update_params(self) -> None:
        values = dict(self.params)
        for name in (
            "api_key",
            "token_url",
            "pipeline",
            "language",
            "s3_cus_model_key",
            "chunk_size_bytes",
            "finalize_mode",
            "connect_timeout_ms",
            "finalize_timeout_ms",
            "reconnect_initial_delay_ms",
            "reconnect_max_delay_ms",
            "max_reconnect_attempts",
            "audio_buffer_byte_limit",
        ):
            if name in values:
                setattr(self, name, values.pop(name))
        if "url" in values:
            self.url = values.pop("url")
        self.params = values
        self._validate_complete_config()

    def _validate_complete_config(self) -> None:
        if not self.api_key.strip():
            raise ValueError("api_key is required")
        _validate_endpoint(self.url, websocket=True)
        _validate_endpoint(self.token_url, websocket=False)
        if self.pipeline not in PIPELINE_LANGUAGES:
            raise ValueError(f"unsupported pipeline: {self.pipeline}")
        expected_language = PIPELINE_LANGUAGES[self.pipeline]
        if not self.language:
            self.language = expected_language
        if self.language != expected_language:
            raise ValueError(
                f"language for {self.pipeline} must be {expected_language}"
            )
        if self.chunk_size_bytes != OFFICIAL_CHUNK_SIZE_BYTES:
            raise ValueError(
                "chunk_size_bytes must be exactly 2000 for Yating ASR"
            )
        if self.finalize_mode != FINALIZE_MODE:
            raise ValueError(f"finalize_mode must be {FINALIZE_MODE}")
        if self.reconnect_initial_delay_ms > self.reconnect_max_delay_ms:
            raise ValueError(
                "reconnect_initial_delay_ms must not exceed reconnect_max_delay_ms"
            )

    def token_request(self) -> dict[str, Any]:
        request: dict[str, Any] = {"pipeline": self.pipeline}
        if self.s3_cus_model_key:
            request["options"] = {"s3CusModelKey": self.s3_cus_model_key}
        return request

    def to_str(self, sensitive_handling: bool = True) -> str:
        config = copy.deepcopy(self)
        if sensitive_handling:
            config.api_key = "<redacted>" if config.api_key else ""
            config.url = safe_url(config.url)
            config.token_url = safe_url(config.token_url)
        return str(config)


def _validate_endpoint(value: str, *, websocket: bool) -> None:
    secure_scheme = "wss" if websocket else "https"
    local_scheme = "ws" if websocket else "http"
    try:
        parsed = urlsplit(value)
        hostname = (parsed.hostname or "").lower()
        is_local = hostname in {"localhost", "127.0.0.1", "::1"}
        valid = (
            bool(hostname)
            and not parsed.username
            and not parsed.password
            and not parsed.query
            and not parsed.fragment
            and not any(char.isspace() for char in value)
            and (
                parsed.scheme == secure_scheme
                or (is_local and parsed.scheme == local_scheme)
            )
        )
        _ = parsed.port
    except ValueError:
        valid = False
    if not valid:
        kind = "WebSocket" if websocket else "token"
        raise ValueError(
            f"{kind} URL must use {secure_scheme} and contain no credentials "
            "or query; insecure URLs are allowed only for localhost tests"
        )


def safe_url(value: str) -> str:
    """Return an endpoint without userinfo, query parameters, or fragments."""
    try:
        parsed = urlsplit(value)
        return urlunsplit(
            (
                parsed.scheme,
                parsed.netloc.rsplit("@", 1)[-1],
                parsed.path,
                "",
                "",
            )
        )
    except ValueError:
        return "<invalid endpoint>"


def safe_error(error: Exception) -> str:
    """Remove secrets commonly embedded in validation and transport errors."""
    from pydantic import ValidationError

    if isinstance(error, ValidationError):
        return "; ".join(
            f"{'.'.join(str(part) for part in item['loc'])}: {item['msg']}"
            for item in error.errors(include_input=False, include_url=False)
        )
    message = re.sub(
        r"(?:https?|wss?)://[^\s'\"<>]+",
        lambda match: safe_url(match.group()),
        str(error),
    )
    message = re.sub(r"(?i)(token|key)=([^&\s]+)", r"\1=<redacted>", message)
    return message
