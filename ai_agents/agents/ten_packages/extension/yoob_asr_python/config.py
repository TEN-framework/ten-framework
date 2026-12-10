from typing import Any
import json

from pydantic import BaseModel, Field
from ten_ai_base.utils import encrypt

from .const import YOOB_SAMPLE_RATE

_SENSITIVE_SUBSTRINGS = ("key", "token", "secret", "signature", "password")


def _is_sensitive_key(name: str) -> bool:
    lowered = name.lower()
    return any(token in lowered for token in _SENSITIVE_SUBSTRINGS)


YOOB_DEFAULT_PARAMS = {
    "base_url": "wss://tts-api.yoob.com/v1/audio/transcriptions/stream",
    "model": "yoob-asr-turbo-v1",
    "language": "en",
    "sample_rate": YOOB_SAMPLE_RATE,
    "interim_results": True,
}

YOOB_MODELS = {"yoob-asr-turbo-v1", "yoob-asr-pro-v1"}

# Region-qualified codes reported in ASR results.
_LANGUAGE_MAP = {
    "en": "en-US",
    "zh": "zh-CN",
    "ja": "ja-JP",
    "ko": "ko-KR",
    "de": "de-DE",
    "fr": "fr-FR",
    "es": "es-ES",
    "it": "it-IT",
    "pt": "pt-PT",
    "ru": "ru-RU",
    "nl": "nl-NL",
    "pl": "pl-PL",
    "uk": "uk-UA",
    "hi": "hi-IN",
    "ar": "ar-AE",
    "he": "he-IL",
    "tr": "tr-TR",
}


class YoobASRConfig(BaseModel):
    dump: bool = False
    dump_path: str = "/tmp"
    finalize_timeout_ms: int = 2000
    # 0 retries transient failures without a limit; a positive value bounds
    # them and then reports a fatal error.
    reconnect_max_attempts: int = 0
    params: dict[str, Any] = Field(default_factory=dict)

    def apply_defaults(self) -> None:
        params = self.params if isinstance(self.params, dict) else {}
        for key, value in YOOB_DEFAULT_PARAMS.items():
            params.setdefault(key, value)
        self.params = params

    def validate_config(self) -> None:
        if self.reconnect_max_attempts < 0:
            raise ValueError("reconnect_max_attempts must be 0 or more")
        if self.finalize_timeout_ms <= 0:
            raise ValueError("finalize_timeout_ms must be positive")
        if not self.params.get("api_key"):
            raise ValueError("Yoob API key is required")
        if self.params.get("model") not in YOOB_MODELS:
            raise ValueError(
                f"Unsupported model: {self.params.get('model')}. "
                f"Use one of {sorted(YOOB_MODELS)}"
            )
        if self.params.get("sample_rate") != YOOB_SAMPLE_RATE:
            raise ValueError(
                f"Unsupported sample_rate: {self.params.get('sample_rate')}. "
                f"Yoob streaming transcription takes {YOOB_SAMPLE_RATE} Hz"
            )

    def to_json(self, sensitive_handling: bool = False) -> str:
        config_dict = self.model_dump()
        if sensitive_handling and config_dict["params"]:
            for key, value in list(config_dict["params"].items()):
                if value and _is_sensitive_key(key):
                    config_dict["params"][key] = encrypt(str(value))
        return json.dumps(config_dict)

    @property
    def api_language(self) -> str:
        """The language code the API takes: `en-US` is sent as `en`."""
        language = str((self.params or {}).get("language", "") or "")
        return language.split("-")[0].split("_")[0].lower()

    @property
    def normalized_language(self) -> str:
        language = str((self.params or {}).get("language", "") or "")
        if "-" in language:
            return language
        return _LANGUAGE_MAP.get(language.lower(), language)
