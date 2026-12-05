"""Extension properties turned into one Reson8 session request.

Every rule that mirrors a deterministic vendor rejection fails here, once,
with the reason, instead of as a refused upgrade on every reconnect.
"""

import re
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import unquote_plus, urlencode, urlsplit

from pydantic import BaseModel, Field

from .const import (
    DEFAULT_FINALIZE_TIMEOUT_MS,
    DEFAULT_MODEL,
    DEFAULT_RECONNECT_DELAY_MS,
    DEFAULT_RECONNECT_MAX_ATTEMPTS,
    DEFAULT_URL,
    DROPPED_KEYS,
    LANGUAGE_ALIASES,
    LOCAL_KEYS,
    MAX_PHRASE_LENGTH,
    MAX_PHRASES,
    MODEL_LANGUAGES,
    MODELS,
    PINNED_QUERY,
    REPORTED_LANGUAGE,
)

ENUM_PARAMS = {
    "filler_mode": ("clean", "natural", "verbatim"),
    "number_format": ("digits", "words"),
}
FLAG_PARAMS = ("include_words", "include_confidence")
# Keys with a rule of their own; everything else is passed through.
HANDLED_KEYS = frozenset(
    {"model", "language", "phrases", "custom_model_id", "bias_strength"}
    | {"patterns"}
    | set(ENUM_PARAMS)
    | set(FLAG_PARAMS)
    | LOCAL_KEYS,
)
_HOTWORD_WEIGHT = re.compile(r"\|\s*[0-9.]+\s*$")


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
    """What one connection is opened with."""

    url: str
    headers: dict[str, str]
    query: dict[str, str]
    model: str
    languages: list[str]
    reported_language: str
    warnings: list[str] = field(default_factory=list)

    def full_url(self) -> str:
        separator = "&" if "?" in self.url else "?"
        return f"{self.url}{separator}{urlencode(self.query)}"

    def summary(self) -> dict[str, Any]:
        """Allow-listed settings for logs: no values a caller typed freely."""
        listed = (
            "model",
            "language",
            *PINNED_QUERY,
            *ENUM_PARAMS,
            *FLAG_PARAMS,
        )
        return {
            "settings": {k: v for k, v in self.query.items() if k in listed},
            "phrases": (
                len(self.query.get("phrases", "").split(","))
                if "phrases" in self.query
                else 0
            ),
            "patterns": (
                len(self.query.get("patterns", "").split(","))
                if "patterns" in self.query
                else 0
            ),
            "custom_model": "custom_model_id" in self.query,
            "other_keys": sorted(
                set(self.query)
                - set(listed)
                - {"phrases", "patterns", "custom_model_id"},
            ),
        }

    def url_secrets(self) -> list[str]:
        """Values the configured URL carries, both as written and decoded."""
        parts = urlsplit(self.url)
        raw = [
            pair.partition("=")[2]
            for pair in parts.query.split("&")
            if "=" in pair
        ]
        if parts.password:
            raw.append(parts.password)
        return raw + [unquote_plus(value) for value in raw]

    def safe_url(self) -> str:
        """The URL for logs: path and query keys only (phrases can be names)."""
        parts = urlsplit(self.url)
        host = parts.hostname or ""
        if parts.port:
            host = f"{host}:{parts.port}"
        return f"{parts.scheme}://{host}{parts.path}?{','.join(self.query)}"


class Reson8Config(BaseModel):
    dump: bool = False
    dump_path: str = (
        "/tmp"  # noqa: S108 - default dump dir, overridden by config
    )
    finalize_timeout_ms: int = DEFAULT_FINALIZE_TIMEOUT_MS
    reconnect_delay_ms: int = DEFAULT_RECONNECT_DELAY_MS
    reconnect_max_attempts: int = DEFAULT_RECONNECT_MAX_ATTEMPTS
    language: str | None = ""
    hotwords: list[str] | None = None
    # The ASR interface also declares these at the top level; params win.
    url: str | None = None
    headers: dict[str, Any] | None = None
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
        languages, reported = self._resolve_language(params, model, warnings)
        query: dict[str, str] = {"model": model, **PINNED_QUERY}
        if languages:
            query["language"] = ",".join(languages)
        query.update(_vocabulary(params, self.hotwords, model, warnings))
        query.update(_options(params, model))
        query.update(_passthrough(params, warnings))
        return Session(
            url=_url(params.get("url") or self.url or DEFAULT_URL),
            headers=self._headers(params),
            query=query,
            model=model,
            languages=languages,
            reported_language=reported,
            warnings=warnings,
        )

    def _resolve_language(
        self,
        params: dict[str, Any],
        model: str,
        warnings: list[str],
    ) -> tuple[list[str], str]:
        """params.language is the caller's choice: unsupported is fatal, and an
        explicit "" is auto-detect. Only when it is absent is the top-level
        language used. It can be a deployment-wide default rather than a choice
        for this vendor, so one this model cannot take means auto-detect.
        """
        if params.get("language") is not None:
            return _languages(params["language"], model)
        try:
            return _languages(self.language, model)
        except ConfigError as e:
            warnings.append(f"{e}; the vendor detects the language instead")
            return [], ""

    def _headers(self, params: dict[str, Any]) -> dict[str, str]:
        headers: dict[str, str] = {}
        custom = params.get("headers")
        if not isinstance(custom, dict):
            custom = self.headers
        if isinstance(custom, dict):
            headers = {
                str(k): str(v)
                for k, v in custom.items()
                if str(k).lower() != "authorization"
            }
        if self.api_key():
            headers["Authorization"] = f"ApiKey {self.api_key()}"
        return headers


_LOCAL_HOSTS = ("127.0.0.1", "localhost", "::1")


def _url(value: Any) -> str:
    url = str(value).strip()
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        port, parts = -1, None
    if (
        parts is None
        or port == -1
        or parts.scheme not in ("ws", "wss")
        or not parts.hostname
    ):
        raise ConfigError("url must be a ws:// or wss:// URL with a host")
    # The API key and the caller's audio travel on this socket: plain ws:// only
    # to this machine, whatever set the URL.
    if parts.scheme == "ws" and parts.hostname not in _LOCAL_HOSTS:
        raise ConfigError("url must use wss:// unless it is local")
    return url


def report_language(code: str) -> str:
    return REPORTED_LANGUAGE.get(code, code)


def _normalise_language(code: str) -> str:
    lowered = code.strip().lower().replace("_", "-")
    if lowered in LANGUAGE_ALIASES:
        return LANGUAGE_ALIASES[lowered]
    primary = lowered.split("-")[0]
    if primary.startswith("yue"):
        return "yue"
    return LANGUAGE_ALIASES.get(primary, primary)


def _languages(raw: Any, model: str) -> tuple[list[str], str]:
    """Vendor language codes and the language to report for one pinned code."""
    text = str(raw or "").strip()
    if text.lower() in ("", "auto"):
        return [], ""
    originals = [part.strip() for part in text.split(",") if part.strip()]
    codes: list[str] = []
    for original in originals:
        code = _normalise_language(original)
        if code not in MODEL_LANGUAGES[model]:
            raise ConfigError(
                f"language {original!r} is not supported by {model}"
            )
        if code not in codes:
            codes.append(code)
    if len(codes) != 1:
        return codes, ""
    original = originals[0]
    reported = original if "-" in original else report_language(codes[0])
    return codes, reported


def _phrase_list(value: Any) -> list[str]:
    match value:
        case str():
            return value.split(",")
        case list() | tuple():
            return [str(item) for item in value]
        case _:
            return []


def _phrases(
    params: dict[str, Any],
    hotwords: list[str] | None,
    warnings: list[str],
) -> list[str]:
    candidates = [_HOTWORD_WEIGHT.sub("", h) for h in (hotwords or [])]
    candidates += _phrase_list(params.get("phrases"))
    phrases: list[str] = []
    for candidate in candidates:
        phrase = candidate.strip()
        if not phrase or phrase in phrases:
            continue
        if "," in phrase or len(phrase) > MAX_PHRASE_LENGTH:
            warnings.append(
                f"phrase dropped (comma or over {MAX_PHRASE_LENGTH} chars)"
            )
            continue
        phrases.append(phrase)
    if len(phrases) > MAX_PHRASES:
        warnings.append(
            f"{len(phrases)} phrases, only the first {MAX_PHRASES} sent"
        )
        phrases = phrases[:MAX_PHRASES]
    return phrases


def _bias_strength(value: Any) -> str:
    try:
        number = float(value)
    except (TypeError, ValueError):
        number = -1.0
    if isinstance(value, bool) or not 0.0 <= number <= 1.0:
        # Above 1.0 the vendor accepts the session and closes it with 1011.
        raise ConfigError(
            f"bias_strength must be a number in [0, 1], got {value!r}"
        )
    return str(value)


def _vocabulary(
    params: dict[str, Any],
    hotwords: list[str] | None,
    model: str,
    warnings: list[str],
) -> dict[str, str]:
    query: dict[str, str] = {}
    phrases = _phrases(params, hotwords, warnings)
    if phrases:
        query["phrases"] = ",".join(phrases)
    custom_model_id = str(params.get("custom_model_id") or "").strip()
    if custom_model_id:
        query["custom_model_id"] = custom_model_id
    if params.get("bias_strength") is not None:
        query["bias_strength"] = _bias_strength(params["bias_strength"])
    patterns = ",".join(p.strip() for p in _phrase_list(params.get("patterns")))
    if patterns:
        if model != "resonant-1":
            raise ConfigError("patterns are only supported by resonant-1")
        if phrases or custom_model_id:
            raise ConfigError(
                "patterns cannot be combined with phrases or a custom model",
            )
        query["patterns"] = patterns
    return query


def _enum(params: dict[str, Any], key: str) -> str | None:
    value = params.get(key)
    if value is None or value == "":
        return None
    allowed = ENUM_PARAMS[key]
    value = str(value).strip().lower()
    if value not in allowed:
        raise ConfigError(
            f"{key} must be one of {list(allowed)}, got {value!r}"
        )
    return value


def _options(params: dict[str, Any], model: str) -> dict[str, str]:
    query: dict[str, str] = {}
    for key in ENUM_PARAMS:
        value = _enum(params, key)
        if value is not None:
            query[key] = value
    if "number_format" in query and model != "rumble-2":
        raise ConfigError("number_format is only supported by rumble-2")
    for key in FLAG_PARAMS:
        if key in params:
            query[key] = "true" if as_flag(params[key]) else "false"
    return query


def _passthrough(params: dict[str, Any], warnings: list[str]) -> dict[str, str]:
    query: dict[str, str] = {}
    for key, value in params.items():
        if key in PINNED_QUERY or key in DROPPED_KEYS:
            warnings.append(f"params.{key} is not configurable and was dropped")
            continue
        if key in HANDLED_KEYS:
            continue
        match value:
            case bool():
                query[key] = "true" if value else "false"
            case str() | int() | float():
                query[key] = str(value)
            case _:
                warnings.append(f"params.{key} is not a scalar and was dropped")
                continue
        warnings.append(f"params.{key} is passed to the vendor unchecked")
    return query
