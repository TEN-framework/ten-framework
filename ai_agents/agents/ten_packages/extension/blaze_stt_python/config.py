#
# This file is part of TEN Framework, an open source project.
# Licensed under the Apache License, Version 2.0.
# See the LICENSE file for more information.
#
"""Configuration for the Blaze realtime transcription WebSocket."""

from __future__ import annotations

import copy
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlencode, urlsplit, urlunsplit

from pydantic import BaseModel
from ten_ai_base.utils import redact_json

DEFAULT_URL = "wss://api.blaze.vn/v1/audio/transcriptions/realtime"
DEFAULT_MODEL = "blaze-stt-1.5-realtime"
DEFAULT_LANGUAGE = "vi"
SAMPLE_RATE = 16000
REALTIME_PATH = "/v1/audio/transcriptions/realtime"

# Blaze language code -> the BCP-47 tag reported in asr_result.language.
REPORTED_LANGUAGE = {
    "vi": "vi-VN",
    "en": "en-US",
    "th": "th-TH",
    "id": "id-ID",
    "ms": "ms-MY",
    "tl": "fil-PH",
    "ja": "ja-JP",
}
# Spellings accepted for each Blaze code. "auto" lets Blaze detect.
LANGUAGE_ALIASES = {
    "fil": "tl",
    "in": "id",
}
SUPPORTED_LANGUAGES = frozenset(REPORTED_LANGUAGE) | {"auto"}

# Keys the extension consumes; every other params key is sent to Blaze in
# the session.update message, so new Blaze session options work unchanged.
# `vendor` is a selector some hosts add to params; it is not a Blaze option.
_CONSUMED = frozenset(
    {
        "api_key",
        "url",
        "base_url",
        "model",
        "language",
        "sample_rate",
        "headers",
        "vendor",
    }
)
_SESSION_LISTS = frozenset({"languages", "keywords"})
_SESSION_STRINGS = frozenset({"topic", "context"})
_SESSION_BOOLS = frozenset({"strict_language", "diarize"})
_TURN_TYPES = frozenset({"auto", "manual"})


def normalize_language(value: Any) -> str:
    """Map vi-VN, EN, fil and similar to the Blaze code, or raise."""
    if not isinstance(value, str) or not value.strip():
        raise ValueError("params.language must be a non-empty string")
    code = value.strip().replace("_", "-").split("-")[0].lower()
    code = LANGUAGE_ALIASES.get(code, code)
    if code not in SUPPORTED_LANGUAGES:
        raise ValueError(
            f"params.language {value!r} is not supported; use one of "
            f"{', '.join(sorted(SUPPORTED_LANGUAGES))}"
        )
    return code


def _endpoint(params: dict[str, Any]) -> str:
    """params.url wins over params.base_url; both default to Blaze."""
    url = params.get("url")
    if url is None or url == "":
        base = params.get("base_url")
        if base is None or base == "":
            return DEFAULT_URL
        if not isinstance(base, str):
            raise ValueError("params.base_url must be a string")
        parts = urlsplit(base.strip())
        url = urlunsplit(
            (
                parts.scheme,
                parts.netloc,
                parts.path.rstrip("/") + REALTIME_PATH,
                "",
                "",
            )
        )
    if not isinstance(url, str):
        raise ValueError("params.url must be a string")
    parts = urlsplit(url.strip())
    scheme = {"https": "wss", "http": "ws"}.get(parts.scheme, parts.scheme)
    if scheme not in ("ws", "wss") or not parts.hostname:
        raise ValueError("params.url must be a ws(s) or http(s) URL")
    if parts.username or parts.password:
        raise ValueError("params.url must not carry credentials")
    if parts.query or parts.fragment:
        raise ValueError("params.url must not carry a query or fragment")
    _ = parts.port  # raises ValueError for a malformed port
    return urlunsplit((scheme, parts.netloc, parts.path, "", ""))


def _headers(params: dict[str, Any], api_key: str) -> dict[str, str]:
    """params.headers, with the protocol's Authorization always winning."""
    custom = params.get("headers") or {}
    if not isinstance(custom, dict) or not all(
        isinstance(k, str) and isinstance(v, str) for k, v in custom.items()
    ):
        raise ValueError("params.headers must map strings to strings")
    headers = {k: v for k, v in custom.items() if k.lower() != "authorization"}
    headers["Authorization"] = f"Bearer {api_key}"
    return headers


def _hotword(value: str) -> str:
    """A hotword without the `|weight` suffix some hosts add."""
    return value.split("|", 1)[0].strip()


def _session(params: dict[str, Any], hotwords: list[str]) -> dict[str, Any]:
    """The session.update body: typed known options plus passthrough keys."""
    params = dict(params)
    if hotwords:
        keywords = params.get("keywords") or []
        if isinstance(keywords, str):
            keywords = keywords.split(",")
        params["keywords"] = list(keywords) + [_hotword(h) for h in hotwords]
    session: dict[str, Any] = {}
    for key, value in params.items():
        if key in _CONSUMED or value is None:
            continue
        if key in _SESSION_LISTS:
            if isinstance(value, str):
                value = [item.strip() for item in value.split(",")]
            if not isinstance(value, list) or not all(
                isinstance(item, str) for item in value
            ):
                raise ValueError(f"params.{key} must be a list of strings")
            value = list(
                dict.fromkeys(item.strip() for item in value if item.strip())
            )
            if key == "languages":
                value = [normalize_language(item) for item in value]
            if not value:
                continue
        elif key in _SESSION_STRINGS:
            if not isinstance(value, str):
                raise ValueError(f"params.{key} must be a string")
            value = value.strip()
            if not value:
                continue
        elif key in _SESSION_BOOLS:
            if not isinstance(value, bool):
                raise ValueError(f"params.{key} must be a boolean")
        elif key == "turn_detection":
            if not isinstance(value, dict):
                raise ValueError("params.turn_detection must be an object")
            kind = value.get("type", "auto")
            if kind not in _TURN_TYPES:
                raise ValueError(
                    "params.turn_detection.type must be auto or manual"
                )
        session[key] = value
    return session


@dataclass
class Session:
    """Everything one connection needs, derived once from the config."""

    url: str
    api_key: str
    model: str
    language: str
    session_update: dict[str, Any] = field(default_factory=dict)
    headers: dict[str, str] = field(default_factory=dict)
    # Settings that were adjusted rather than refused, for the config log.
    warnings: list[str] = field(default_factory=list)

    def full_url(self) -> str:
        query = urlencode({"model": self.model, "language": self.language})
        return f"{self.url}?{query}"

    @property
    def reported_language(self) -> str:
        """BCP-47 for asr_result; empty when Blaze detects the language."""
        return REPORTED_LANGUAGE.get(self.language, "")

    def summary(self) -> str:
        return (
            f"model={self.model}, language={self.language}, "
            f"session_keys={sorted(self.session_update)}, "
            f"header_names={sorted(self.headers)}"
        )


class BlazeSTTConfig(BaseModel):
    """Extension properties. Vendor options live in params."""

    dump: bool = False
    dump_path: str = "/tmp"
    finalize_timeout_ms: int = 1500
    reconnect_delay_ms: int = 500
    reconnect_max_attempts: int = 0
    # The host's ASR language, used when params.language is not set.
    language: str | None = ""
    # The host's ASR hotwords, added to params.keywords.
    hotwords: list[str] | None = None
    params: dict[str, Any] = {}

    def api_key(self) -> str:
        key = self.params.get("api_key")
        return key.strip() if isinstance(key, str) else ""

    def build(self) -> Session:
        """Validate params and derive the connection settings, or raise."""
        params = copy.deepcopy(self.params or {})
        if not isinstance(params, dict):
            raise ValueError("params must be an object")
        api_key = self.api_key()
        if not api_key:
            raise ValueError("params.api_key is required")
        model = params.get("model", DEFAULT_MODEL)
        if not isinstance(model, str) or not model.strip():
            raise ValueError("params.model must be a non-empty string")
        rate = params.get("sample_rate", SAMPLE_RATE)
        if isinstance(rate, bool) or rate != SAMPLE_RATE:
            raise ValueError(
                f"params.sample_rate must be {SAMPLE_RATE}: Blaze realtime "
                "transcription takes 16 kHz mono PCM only"
            )
        if self.finalize_timeout_ms <= 0:
            raise ValueError("finalize_timeout_ms must be positive")
        warnings: list[str] = []
        hotwords = [
            h
            for h in (self.hotwords or [])
            if isinstance(h, str) and _hotword(h)
        ]
        return Session(
            url=_endpoint(params),
            api_key=api_key,
            model=model.strip(),
            language=self._language(params, warnings),
            session_update=_session(params, hotwords),
            headers=_headers(params, api_key),
            warnings=warnings,
        )

    def _language(self, params: dict[str, Any], warnings: list[str]) -> str:
        """params.language is the caller's choice: unsupported is fatal. The
        top-level language can be a host-wide default, so one Blaze cannot
        take makes Blaze detect the language instead."""
        if params.get("language") not in (None, ""):
            return normalize_language(params["language"])
        if not self.language:
            return DEFAULT_LANGUAGE
        try:
            return normalize_language(self.language)
        except ValueError as e:
            warnings.append(f"{e}; Blaze detects the language instead")
            return "auto"

    def safe_params(self) -> dict[str, Any]:
        """params for the config log, with secrets masked at any depth."""
        return redact_json(copy.deepcopy(self.params or {}))
