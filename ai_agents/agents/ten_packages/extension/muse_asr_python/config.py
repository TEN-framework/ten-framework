"""Extension properties turned into one Muse Voice Transcribe session handshake.

Every rule that mirrors a deterministic vendor rejection fails here, once,
with the reason, instead of as a refused session on every reconnect.
"""

import re
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit

from pydantic import BaseModel, Field

from .const import (
    DEFAULT_FINALIZE_TIMEOUT_MS,
    DEFAULT_MODEL,
    DEFAULT_RECONNECT_DELAY_MS,
    DEFAULT_RECONNECT_MAX_ATTEMPTS,
    DEFAULT_URL,
    LANGUAGE_NAMES,
    LOCAL_KEYS,
    MAX_KEYWORD_LENGTH,
    MAX_KEYWORDS,
    MAX_LANGUAGE_BIAS,
    MODELS,
    PINNED_HANDSHAKE,
    REPORTED_LANGUAGE,
)

# Keys with a rule of their own; everything else is passed through.
HANDLED_KEYS = frozenset(
    {"model", "language", "language_bias", "languageBias", "keywords"}
    | LOCAL_KEYS,
)
_HOTWORD_WEIGHT = re.compile(r"\|\s*[0-9.]+\s*$")
_LOCAL_HOSTS = ("127.0.0.1", "localhost", "::1")
_NAMES = {name.casefold(): name for name in REPORTED_LANGUAGE}


class ConfigError(ValueError):
    """A session request the vendor would refuse every time."""


@dataclass
class Session:
    """What every connection of one extension instance is opened with.

    `handshake` carries no credentials: the connection adds them.
    """

    handshake: dict[str, Any]
    url: str
    model: str
    language_bias: list[str]
    reported_language: str
    warnings: list[str] = field(default_factory=list)


class MuseConfig(BaseModel):
    dump: bool = False
    dump_path: str = (
        "/tmp"  # noqa: S108 - default dump dir, overridden by config
    )
    finalize_timeout_ms: int = DEFAULT_FINALIZE_TIMEOUT_MS
    reconnect_delay_ms: int = DEFAULT_RECONNECT_DELAY_MS
    reconnect_max_attempts: int = DEFAULT_RECONNECT_MAX_ATTEMPTS
    language: str | None = ""
    hotwords: list[str] | None = None
    params: dict[str, Any] = Field(default_factory=dict)

    def api_key(self) -> str:
        """The key alone; a "Bearer " prefix given with it is removed."""
        params = self.params if isinstance(self.params, dict) else {}
        key = str(params.get("api_key") or "").strip()
        parts = key.split(None, 1)
        if len(parts) == 2 and parts[0].casefold() == "bearer":
            return parts[1].strip()
        return key

    def build(self) -> Session:
        params = self.params if isinstance(self.params, dict) else {}
        warnings: list[str] = []
        model = str(params.get("model") or DEFAULT_MODEL).strip()
        if model not in MODELS:
            raise ConfigError(
                f"model must be one of {list(MODELS)}, got {model!r}"
            )
        bias = self._resolve_languages(params, warnings)
        handshake: dict[str, Any] = {**PINNED_HANDSHAKE, "model": model}
        keywords = _keywords(params, self.hotwords, warnings)
        if keywords:
            handshake["keywords"] = keywords
        if bias:
            handshake["languageBias"] = bias
        handshake.update(_passthrough(params, warnings))
        return Session(
            handshake=handshake,
            url=ws_url(params.get("url") or DEFAULT_URL),
            model=model,
            language_bias=bias,
            reported_language=(
                _reported(params, self.language, bias[0])
                if len(bias) == 1
                else ""
            ),
            warnings=warnings,
        )

    def _resolve_languages(
        self, params: dict[str, Any], warnings: list[str]
    ) -> list[str]:
        """params.language_bias, then params.language, are the caller's
        choice: an unsupported one is fatal, and "auto" (or "") detects the
        language. Only when both are absent is the top-level language used.
        That can be a deployment-wide default rather than a choice for this
        vendor, so one it cannot take means auto-detect.
        """
        for key in ("language_bias", "languageBias"):
            if params.get(key) is not None:
                return _language_bias(params[key])
        if params.get("language") is not None:
            return _language_bias([params["language"]])
        try:
            return _language_bias([self.language])
        except ConfigError as e:
            warnings.append(f"{e}; the vendor detects the language instead")
            return []


def ws_url(value: Any) -> str:
    """A WebSocket address: wss://, or plain ws:// only to this machine.

    The API key and the caller's audio travel on this socket.
    """
    url = str(value).strip()
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        port, parts = -1, None
    if (
        parts is None
        or port == -1
        or parts.scheme not in ("wss", "ws")
        or not parts.hostname
    ):
        raise ConfigError("url must be a wss:// URL with a host")
    if parts.scheme == "ws" and parts.hostname not in _LOCAL_HOSTS:
        raise ConfigError("url must use wss:// unless it is local")
    return url


def language_name(raw: Any) -> str:
    """The vendor's name for a language given as a name or a BCP-47 code;
    "" for auto-detect.
    """
    original = str(raw or "").strip()
    if original.lower() in ("", "auto"):
        return ""
    name = _NAMES.get(original.casefold())
    if name is not None:
        return name
    code = original.lower().replace("_", "-").split("-")[0]
    name = LANGUAGE_NAMES.get(code)
    if name is None:
        raise ConfigError(
            f"language {original!r} is not supported; use one of "
            f"{sorted(REPORTED_LANGUAGE)}, a code for one, or auto"
        )
    return name


def _language_bias(value: Any) -> list[str]:
    match value:
        case str():
            items: list[Any] = value.split(",")
        case list() | tuple():
            items = list(value)
        case _:
            raise ConfigError("language_bias must be a list of languages")
    bias: list[str] = []
    for item in items:
        name = language_name(item)
        if name and name not in bias:
            bias.append(name)
    if len(bias) > MAX_LANGUAGE_BIAS:
        raise ConfigError(
            f"language_bias takes at most {MAX_LANGUAGE_BIAS} languages"
        )
    return bias


def _reported(params: dict[str, Any], top_level: Any, name: str) -> str:
    """BCP-47 for results: the caller's own regional code when it names the
    same language, else the language's usual one.
    """
    for raw in (params.get("language"), top_level):
        text = str(raw or "").strip()
        if "-" not in text:
            continue
        try:
            if language_name(text) == name:
                return text
        except ConfigError:
            continue
    return REPORTED_LANGUAGE[name]


def _keyword_list(value: Any) -> list[str]:
    match value:
        case str():
            return value.split(",")
        case list() | tuple():
            return [str(item) for item in value]
        case _:
            return []


def _keywords(
    params: dict[str, Any],
    hotwords: list[str] | None,
    warnings: list[str],
) -> list[str]:
    candidates = [_HOTWORD_WEIGHT.sub("", h) for h in (hotwords or [])]
    candidates += _keyword_list(params.get("keywords"))
    keywords: list[str] = []
    for candidate in candidates:
        term = candidate.strip()
        if not term or term in keywords:
            continue
        if len(term) > MAX_KEYWORD_LENGTH:
            warnings.append(
                f"keyword dropped (over {MAX_KEYWORD_LENGTH} chars)"
            )
            continue
        keywords.append(term)
    if len(keywords) > MAX_KEYWORDS:
        warnings.append(
            f"{len(keywords)} keywords, only the first {MAX_KEYWORDS} sent"
        )
        keywords = keywords[:MAX_KEYWORDS]
    return keywords


def _passthrough(params: dict[str, Any], warnings: list[str]) -> dict[str, Any]:
    """Unknown keys go to the vendor, which refuses any it does not accept."""
    handshake: dict[str, Any] = {}
    for key, value in params.items():
        if key in HANDLED_KEYS:
            continue
        if key in PINNED_HANDSHAKE or key == "authorization":
            warnings.append(f"params.{key} is not configurable and was dropped")
            continue
        handshake[key] = value
        warnings.append(f"params.{key} is passed to the vendor unchecked")
    return handshake
