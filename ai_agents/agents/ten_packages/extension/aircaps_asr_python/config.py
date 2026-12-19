"""Extension properties turned into one AirCaps Live-1 session request.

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
    DEFAULT_LOOKUP_URL,
    DEFAULT_MODEL,
    DEFAULT_RECONNECT_DELAY_MS,
    DEFAULT_RECONNECT_MAX_ATTEMPTS,
    END_OF_TURN_MODES,
    END_OF_TURN_RANGES,
    LANGUAGES,
    LOCAL_KEYS,
    MAX_KEYTERM_LENGTH,
    MAX_KEYTERMS,
    MODELS,
    PINNED_START,
    REPORTED_LANGUAGE,
)

FLAG_PARAMS = ("smart_format", "background_suppression", "end_of_turn")
# Keys with a rule of their own; everything else is passed through.
HANDLED_KEYS = frozenset(
    {"model", "language", "keyterms", "end_of_turn_mode", "max_turn_silence_ms"}
    | set(FLAG_PARAMS)
    | set(END_OF_TURN_RANGES)
    | LOCAL_KEYS,
)
_HOTWORD_WEIGHT = re.compile(r"\|\s*[0-9.]+\s*$")
_LOCAL_HOSTS = ("127.0.0.1", "localhost", "::1")


class ConfigError(ValueError):
    """A session request the vendor would refuse every time."""


def as_flag(value: Any) -> bool:
    """Read a flag that may arrive as a string ("false" is false)."""
    match value:
        case bool():
            return value
        case str():
            return value.strip().lower() in ("1", "true", "yes", "on")
        case int() | float():
            return value != 0
        case _:
            return False


@dataclass
class Session:
    """What every connection of one extension instance is opened with."""

    start: dict[str, Any]
    lookup_url: str
    # A fixed WebSocket address skips the lookup.
    url: str | None
    model: str
    language: str
    reported_language: str
    warnings: list[str] = field(default_factory=list)


class AirCapsConfig(BaseModel):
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
        params = self.params if isinstance(self.params, dict) else {}
        return str(params.get("api_key") or "").strip()

    def build(self) -> Session:
        params = self.params if isinstance(self.params, dict) else {}
        warnings: list[str] = []
        model = str(params.get("model") or DEFAULT_MODEL).strip()
        if model not in MODELS:
            raise ConfigError(
                f"model must be one of {list(MODELS)}, got {model!r}"
            )
        language, reported = self._resolve_language(params, warnings)
        start: dict[str, Any] = {"type": "start", **PINNED_START}
        start["model"] = model
        start["language"] = language
        keyterms = _keyterms(params, self.hotwords, warnings)
        if keyterms:
            start["keyterms"] = keyterms
        start.update(_flags(params, language))
        start.update(_end_of_turn(params))
        start.update(_passthrough(params, warnings))
        url = params.get("url")
        return Session(
            start=start,
            lookup_url=_https_url(
                params.get("lookup_url") or DEFAULT_LOOKUP_URL
            ),
            url=ws_url(url) if url else None,
            model=model,
            language=language,
            reported_language=reported,
            warnings=warnings,
        )

    def _resolve_language(
        self, params: dict[str, Any], warnings: list[str]
    ) -> tuple[str, str]:
        """params.language is the caller's choice: unsupported is fatal, and
        "auto" (or an explicit "") is auto-detect. Only when it is absent is the
        top-level language used. That can be a deployment-wide default rather
        than a choice for this vendor, so one it cannot take means auto-detect.
        """
        if params.get("language") is not None:
            return _language(params["language"])
        try:
            return _language(self.language)
        except ConfigError as e:
            warnings.append(f"{e}; the vendor detects the language instead")
            return "auto", ""


def ws_url(value: Any) -> str:
    """A WebSocket address: wss://, or plain ws:// only to this machine.

    The API key and the caller's audio travel on this socket, whatever set the
    address (the caller, or the vendor's own lookup).
    """
    return _checked_url(value, ("wss", "ws"))


def _https_url(value: Any) -> str:
    """The lookup address, which carries the API key: https://, or http:// locally."""
    return _checked_url(value, ("https", "http"))


def _checked_url(value: Any, schemes: tuple[str, str]) -> str:
    secure, plain = schemes
    url = str(value).strip()
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        port, parts = -1, None
    if (
        parts is None
        or port == -1
        or parts.scheme not in schemes
        or not parts.hostname
    ):
        raise ConfigError(f"url must be a {secure}:// URL with a host")
    if parts.scheme == plain and parts.hostname not in _LOCAL_HOSTS:
        raise ConfigError(f"url must use {secure}:// unless it is local")
    return url


def report_language(code: str) -> str:
    return REPORTED_LANGUAGE.get(code, code)


def _language(raw: Any) -> tuple[str, str]:
    """The vendor language code, and the language to report in results."""
    original = str(raw or "").strip()
    if original.lower() in ("", "auto"):
        return "auto", ""
    code = original.lower().replace("_", "-").split("-")[0]
    if code not in LANGUAGES:
        raise ConfigError(
            f"language {original!r} is not supported; use one of "
            f"{sorted(LANGUAGES)} or auto"
        )
    reported = original if "-" in original else report_language(code)
    return code, reported


def _keyterm_list(value: Any) -> list[str]:
    match value:
        case str():
            return value.split(",")
        case list() | tuple():
            return [str(item) for item in value]
        case _:
            return []


def _keyterms(
    params: dict[str, Any],
    hotwords: list[str] | None,
    warnings: list[str],
) -> list[str]:
    candidates = [_HOTWORD_WEIGHT.sub("", h) for h in (hotwords or [])]
    candidates += _keyterm_list(params.get("keyterms"))
    keyterms: list[str] = []
    for candidate in candidates:
        term = candidate.strip()
        if not term or term in keyterms:
            continue
        if len(term) > MAX_KEYTERM_LENGTH:
            warnings.append(
                f"key term dropped (over {MAX_KEYTERM_LENGTH} chars)"
            )
            continue
        keyterms.append(term)
    if len(keyterms) > MAX_KEYTERMS:
        warnings.append(
            f"{len(keyterms)} key terms, only the first {MAX_KEYTERMS} sent"
        )
        keyterms = keyterms[:MAX_KEYTERMS]
    return keyterms


def _flags(params: dict[str, Any], language: str) -> dict[str, bool]:
    """Booleans the vendor accepts only as JSON booleans."""
    flags = {key: as_flag(params[key]) for key in FLAG_PARAMS if key in params}
    if flags.get("smart_format") and language != "en":
        raise ConfigError("smart_format needs language en")
    return flags


def _number(key: str, value: Any) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        number = float("nan")
    if isinstance(value, bool) or number != number:
        raise ConfigError(f"{key} must be a number, got {value!r}")
    return number


def _end_of_turn(params: dict[str, Any]) -> dict[str, Any]:
    settings: dict[str, Any] = {}
    mode = params.get("end_of_turn_mode")
    if mode not in (None, ""):
        mode = str(mode).strip().lower()
        if mode not in END_OF_TURN_MODES:
            raise ConfigError(
                f"end_of_turn_mode must be one of {list(END_OF_TURN_MODES)}, "
                f"got {mode!r}"
            )
        settings["end_of_turn_mode"] = mode
    for key, (low, high) in END_OF_TURN_RANGES.items():
        if params.get(key) is None:
            continue
        number = _number(key, params[key])
        if not low <= number <= high:
            raise ConfigError(f"{key} must be in [{low:g}, {high:g}]")
        settings[key] = int(number) if key.endswith("_ms") else number
    if params.get("max_turn_silence_ms") is not None:
        number = _number("max_turn_silence_ms", params["max_turn_silence_ms"])
        if number != 0 and not 500 <= number <= 5000:
            raise ConfigError("max_turn_silence_ms must be 0 or in [500, 5000]")
        settings["max_turn_silence_ms"] = int(number)
    return settings


def _passthrough(params: dict[str, Any], warnings: list[str]) -> dict[str, Any]:
    """Unknown keys go to the vendor, which refuses any it does not accept."""
    start: dict[str, Any] = {}
    for key, value in params.items():
        if key in HANDLED_KEYS:
            continue
        if key in PINNED_START or key == "type":
            warnings.append(f"params.{key} is not configurable and was dropped")
            continue
        start[key] = value
        warnings.append(f"params.{key} is passed to the vendor unchecked")
    return start
