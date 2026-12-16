#
# This file is part of TEN Framework, an open source project.
# Licensed under the Apache License, Version 2.0.
# See the LICENSE file for more information.
#
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from pydantic import BaseModel, Field
from ten_ai_base.utils import encrypt

DEFAULT_URL = "wss://api.shisa.ai/ws/asr/realtime"
SAMPLE_RATE = 16000
LANGUAGES = {"ja", "en", "zh"}
LANGUAGE_LOCALES = {"ja": "ja-JP", "en": "en-US", "zh": "zh-CN"}
MAX_GLOBAL_HOTWORDS = 50
MAX_HOTWORD_LANGUAGES = 5
MAX_HOTWORDS_PER_LANGUAGE = 100
MAX_MAPPED_HOTWORDS = 300


def redact_url(value: str) -> str:
    """Keep scheme, host, port and path; drop user-info, query, fragment."""
    if not value:
        return value
    try:
        parts = urlsplit(value)
        if not parts.hostname:
            return "[REDACTED_URL]"
        netloc = parts.hostname
        if parts.port is not None:
            netloc = f"{netloc}:{parts.port}"
        return urlunsplit((parts.scheme, netloc, parts.path, "", ""))
    except ValueError:
        return "[REDACTED_URL]"


def normalize_language(value: str) -> str:
    """Accept ``ja``, ``ja-JP``, ``en_US`` etc. and return Shisa's code."""
    text = str(value or "").strip().replace("_", "-").lower()
    if text == "auto":
        return text
    return text.split("-", 1)[0]


def _check_hotwords(words: Any, limit: int, name: str) -> None:
    if not isinstance(words, list):
        raise ValueError(f"{name} must be a list of strings")
    if len(words) > limit:
        raise ValueError(f"{name} may contain at most {limit} items")
    seen: set[str] = set()
    for word in words:
        if not isinstance(word, str) or not 1 <= len(word) <= 100:
            raise ValueError(f"{name} items must be 1-100 character strings")
        if word != word.strip() or any(ord(c) < 32 for c in word):
            raise ValueError(
                f"{name} items must not have surrounding whitespace or "
                "control characters"
            )
        key = word.casefold()
        if key in seen:
            raise ValueError(f"{name} items must be unique")
        seen.add(key)


class ShisaASRConfig(BaseModel):
    """Configuration for Shisa AI realtime ASR."""

    api_key: str = ""
    url: str = DEFAULT_URL
    language: str = "ja"
    default_language: str = ""
    language_detection_mode: str = "session"
    hotwords: list[str] = Field(default_factory=list)
    hotwords_by_language: dict[str, list[str]] | None = None
    sample_rate: int = SAMPLE_RATE
    # Finalize has no vendor message. The extension keeps the stream
    # advancing (real audio or injected silence) until the server's VAD
    # closes and finalizes the pending utterance, bounded by this timeout.
    finalize_timeout_ms: int = 8000
    # Trailing non-voiced audio the server must receive without opening an
    # utterance before speech that it has not yet reported is considered
    # silence.
    finalize_grace_ms: int = 800
    # PCM16 RMS above which a frame counts as voiced for finalize gating.
    voiced_rms_threshold: int = 300
    dump: bool = False
    dump_path: str = "/tmp"
    params: dict[str, Any] = Field(default_factory=dict)

    def update(self, params: dict[str, Any]) -> None:
        """Apply values supplied through the extension's params property."""
        for key, value in params.items():
            if key != "params" and hasattr(self, key):
                setattr(self, key, value)
        self.language = normalize_language(self.language)
        if self.default_language:
            self.default_language = normalize_language(self.default_language)

    def validate_config(self) -> None:
        if not self.api_key.strip():
            raise ValueError("api_key is required")
        parts = urlsplit(self.url)
        if parts.scheme not in {"ws", "wss"} or not parts.hostname:
            raise ValueError("url must be a ws:// or wss:// URL with a host")
        if parts.username or parts.password or parts.query or parts.fragment:
            raise ValueError(
                "url must not contain credentials, a query or a fragment"
            )
        if self.sample_rate != SAMPLE_RATE:
            raise ValueError("sample_rate must be 16000 for Shisa realtime ASR")
        if self.language not in LANGUAGES | {"auto"}:
            raise ValueError("language must be ja, en, zh or auto")
        if self.language == "auto":
            if self.default_language and self.default_language not in LANGUAGES:
                raise ValueError("default_language must be ja, en or zh")
            if self.language_detection_mode not in {"session", "utterance"}:
                raise ValueError(
                    "language_detection_mode must be session or utterance"
                )
        _check_hotwords(self.hotwords, MAX_GLOBAL_HOTWORDS, "hotwords")
        if self.hotwords_by_language is not None:
            mapping = self.hotwords_by_language
            if len(mapping) > MAX_HOTWORD_LANGUAGES:
                raise ValueError(
                    "hotwords_by_language may have at most "
                    f"{MAX_HOTWORD_LANGUAGES} languages"
                )
            total = 0
            for key, words in mapping.items():
                if len(key) != 2 or not key.isascii() or not key.islower():
                    raise ValueError(
                        "hotwords_by_language keys must be two-letter "
                        "lowercase codes"
                    )
                _check_hotwords(
                    words,
                    MAX_HOTWORDS_PER_LANGUAGE,
                    f"hotwords_by_language.{key}",
                )
                total += len(words)
            if total > MAX_MAPPED_HOTWORDS:
                raise ValueError(
                    "hotwords_by_language may hold at most "
                    f"{MAX_MAPPED_HOTWORDS} items in total"
                )
        if not 1000 <= self.finalize_timeout_ms <= 60000:
            raise ValueError("finalize_timeout_ms must be 1000-60000")
        if not 0 <= self.finalize_grace_ms <= self.finalize_timeout_ms:
            raise ValueError(
                "finalize_grace_ms must be between 0 and finalize_timeout_ms"
            )
        if self.voiced_rms_threshold < 0:
            raise ValueError("voiced_rms_threshold must not be negative")

    def session_update(self) -> dict[str, Any]:
        session: dict[str, Any] = {
            "input_audio_format": "pcm_s16le",
            "sample_rate": SAMPLE_RATE,
            "channels": 1,
            "language": self.language,
        }
        if self.language == "auto":
            if self.default_language:
                session["default_language"] = self.default_language
            session["language_detection_mode"] = self.language_detection_mode
        if self.hotwords:
            session["hotwords"] = list(self.hotwords)
        if self.hotwords_by_language:
            session["hotwords_by_language"] = {
                key: list(words)
                for key, words in self.hotwords_by_language.items()
            }
        return {"type": "session.update", "session": session}

    def to_str(self, sensitive_handling: bool = True) -> str:
        config = self.model_copy(deep=True)
        if sensitive_handling:
            if config.api_key:
                config.api_key = encrypt(config.api_key)
            params = dict(config.params)
            if params.get("api_key"):
                params["api_key"] = encrypt(str(params["api_key"]))
            if isinstance(params.get("url"), str):
                params["url"] = redact_url(params["url"])
            config.params = params
            config.url = redact_url(config.url)
        return config.model_dump_json()
