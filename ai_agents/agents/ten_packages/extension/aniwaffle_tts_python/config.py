#
# This file is part of TEN Framework, an open source project.
# Licensed under the Apache License, Version 2.0.
# See the LICENSE file for more information.
#
import json
import os
import re
from pathlib import Path
from typing import Any
from urllib.parse import SplitResult, urlsplit

from pydantic import (
    BaseModel,
    Field,
    SecretStr,
    ValidationError,
    field_validator,
    model_validator,
)

STREAM_PATH = "/v1/tts/stream"
ANIWAFFLE_HOSTS = ("aniwaffle.com", "jp.aniwaffle.com")
LOOPBACK_HOSTS = ("127.0.0.1", "::1", "localhost")
KEY_VARIABLE = "ANIWAFFLE_API_KEY"

_MANIFEST = json.loads(
    Path(__file__).with_name("manifest.json").read_text(encoding="utf-8")
)
# Tells Aniwaffle which integration and version is calling, nothing else.
CLIENT_NAME = f"ten/{_MANIFEST['version']}"


class Params(BaseModel, extra="forbid"):
    api_key: SecretStr = SecretStr("")
    url: str = ""
    base_url: str = "wss://aniwaffle.com"
    model: str = "waffle:0.1-flash-preview"
    voice_id: str = "builtin_voice_068"
    sample_rate: int = 24000
    # In UTF-16 code units. 500 is the smallest limit of any plan; 100 is
    # enough for one word inside three tags.
    max_request_chars: int = Field(default=500, ge=100, le=20000)
    realtime: bool | None = None

    @model_validator(mode="before")
    @classmethod
    def drop_empty(cls, values: Any) -> Any:
        """`${env:NAME|}` is an empty string when the variable is not set."""
        if not isinstance(values, dict):
            return values
        return {k: v for k, v in values.items() if v is not None and v != ""}

    @field_validator("sample_rate")
    @classmethod
    def supported_rate(cls, value: int) -> int:
        if value not in (24000, 44100, 48000):
            raise ValueError("use 24000, 44100 or 48000")
        return value


class AniwaffleTTSConfig(BaseModel):
    url: str = ""
    dump: bool = False
    dump_path: str = "/tmp"
    params: Params = Params()

    def update_params(self) -> None:
        """Set `url` to the address in use."""
        base = self.params.base_url.rstrip("/") + STREAM_PATH
        url = self.url or self.params.url or base
        self.url = re.sub(r"^http", "ws", url, flags=re.IGNORECASE)

    def validate_params(self) -> None:
        """Refuse a bad key, and an address that must not receive the key."""
        key = self.params.api_key.get_secret_value()
        if not key:
            raise ValueError("params.api_key is required")
        if not re.fullmatch("[!-~]+", key):
            raise ValueError(
                "params.api_key must be ASCII without spaces or line breaks"
            )
        try:
            url = urlsplit(self.url)
            url.port  # pylint: disable=pointless-statement
        except ValueError:  # its text quotes the address
            raise ValueError("url is not a valid address") from None
        if (
            not re.fullmatch("[!-~]+", self.url)
            or not url.hostname
            or "@" in url.netloc
            or url.query
            or url.fragment
        ):
            raise ValueError(
                "url must be an address without a user name, query or fragment"
            )
        if url.scheme != "wss" and not (
            url.scheme == "ws" and url.hostname in LOOPBACK_HOSTS
        ):
            raise ValueError("url must start with wss:// or https://")
        if not _is_aniwaffle(url) and key == os.environ.get(KEY_VARIABLE):
            raise ValueError(
                f"{KEY_VARIABLE} is only sent to aniwaffle.com; set "
                "params.api_key to the key of the configured address"
            )

    def headers(self) -> dict[str, str]:
        key = self.params.api_key.get_secret_value()
        headers = {"Authorization": f"Bearer {key}"}
        if _is_aniwaffle(urlsplit(self.url)):
            headers["X-Aniwaffle-Client"] = CLIENT_NAME
        return headers

    def request(self) -> dict[str, Any]:
        """The `request` of Aniwaffle's start event."""
        return {
            "output_format": f"pcm_{self.params.sample_rate}",
            **self.params.model_dump(
                include={"model", "voice_id", "realtime"}, exclude_none=True
            ),
        }

    def to_str(self) -> str:
        """The settings that are safe to log."""
        fields = {"model", "voice_id", "sample_rate", "max_request_chars"}
        params = self.params.model_dump(include=fields)
        host = urlsplit(self.url).hostname
        return json.dumps({"host": host, **params, "dump": self.dump})


def _is_aniwaffle(url: SplitResult) -> bool:
    return (
        url.scheme == "wss"
        and url.hostname in ANIWAFFLE_HOSTS
        and url.port in (None, 443)
    )


def config_error(error: Exception) -> str:
    """Describe a configuration error without quoting configured values."""
    if isinstance(error, ValidationError):
        return "; ".join(
            f"{'.'.join(str(part) for part in item['loc'])}: {item['msg']}"
            for item in error.errors(include_input=False, include_url=False)
        )
    return str(error)
