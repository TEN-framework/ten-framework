from collections import Counter
from typing import Any, Dict

from pydantic import BaseModel, Field
from ten_ai_base.utils import encrypt

# TEN asr_result.language (BCP-47) -> Xfyun autominor word-level lg tag.
ASR_RESULT_LANGUAGE_TO_VENDOR_LG: dict[str, str] = {
    "ar-AE": "ar",
    "ar-EG": "ar",
    "ar-JO": "ar",
    "ar-SA": "ar",
    "bg-BG": "bg",
    "bn-IN": "bn",
    "cs-CZ": "cs",
    "de-DE": "de",
    "el-GR": "el",
    "en-AU": "en",
    "en-CA": "en",
    "en-GB": "en",
    "en-GH": "en",
    "en-HK": "en",
    "en-IE": "en",
    "en-IN": "en",
    "en-KE": "en",
    "en-NG": "en",
    "en-NZ": "en",
    "en-PH": "en",
    "en-SG": "en",
    "en-TZ": "en",
    "en-US": "en",
    "en-ZA": "en",
    "es-ES": "es",
    "es-MX": "es",
    "fa-IR": "fa",
    "fil-PH": "tl",
    "fr-CA": "fr",
    "fr-FR": "fr",
    "ha-NG": "ha",
    "hi-IN": "hi",
    "id-ID": "id",
    "it-IT": "it",
    "ja-JP": "ja",
    "kk-KZ": "kk",
    "ko-KR": "ko",
    "ms-MY": "ms",
    "nl-NL": "nl",
    "pl-PL": "pl",
    "pt-BR": "pt",
    "pt-PT": "pt",
    "ro-RO": "ro",
    "ru-RU": "ru",
    "sv-SE": "sv",
    "sw-KE": "sw",
    "sw-TZ": "sw",
    "ta-IN": "ta",
    "th-TH": "th",
    "tl-PH": "tl",
    "tr-TR": "tr",
    "uk-UA": "uk",
    "ur-IN": "ur",
    "ur-PK": "ur",
    "uz-UZ": "uz",
    "vi-VN": "vi",
    "zh-CN": "cn",
    "zh-HK": "cn",
    "zh-TW": "cn",
}

_CANONICAL_BCP47_BY_VENDOR_LG: dict[str, str] = {
    "cn": "zh-CN",
    "zh": "zh-CN",
    "en": "en-US",
    "ar": "ar-SA",
    "fr": "fr-FR",
    "es": "es-ES",
    "pt": "pt-PT",
    "tl": "tl-PH",
    "sw": "sw-KE",
    "ur": "ur-PK",
}


def _build_vendor_lg_to_bcp47() -> dict[str, str]:
    mapping = dict(_CANONICAL_BCP47_BY_VENDOR_LG)
    for bcp47, lg in ASR_RESULT_LANGUAGE_TO_VENDOR_LG.items():
        mapping.setdefault(lg, bcp47)
    return mapping


VENDOR_LG_TO_BCP47: dict[str, str] = _build_vendor_lg_to_bcp47()


class XfyunDialectASRConfig(BaseModel):
    """Xfyun ASR Configuration for new dialect API"""

    app_id: str = ""
    access_key_id: str = ""
    access_key_secret: str = ""
    language: str = "en-US"

    host: str = "office-api-ast-dx.iflyaisol.com"

    lang: str = "autodialect"  # Languages to recognize when lang is autominor
    recognized_language: str = (
        ""  # Target languages, only valid when lang is autominor*
    )
    audio_encode: str = "pcm"  # Audio encoding format
    samplerate: int = 16000  # Sample rate
    codec: str = "pcm"

    # Engine optimization parameters
    multiFuncData: str = "false"
    use_tts: str = "false"
    nrtMode: str = "true"

    # Legacy parameters for compatibility
    finalize_mode: str = "disconnect"  # "disconnect" or "mute_pkg"
    mute_pkg_duration_ms: int = 1000
    reconnect_max_delay: float = Field(default=8.0, ge=0)
    dump: bool = False
    dump_path: str = "/tmp"

    params: Dict[str, Any] = Field(default_factory=dict)

    @property
    def auto_detect(self) -> bool:
        """Whether translator selected the empty-language Auto mode."""
        return self.lang == "autominor_pgs" and not self.recognized_language

    @staticmethod
    def vendor_lg_from_bcp47(language_code: str) -> str | None:
        """Map configured BCP-47 to vendor lg for recognized_language."""
        code = language_code.strip()
        if not code:
            return None
        mapped = ASR_RESULT_LANGUAGE_TO_VENDOR_LG.get(code)
        if mapped is not None:
            return mapped
        if code in VENDOR_LG_TO_BCP47:
            return code
        return None

    @staticmethod
    def _map_language_to_bcp47(language_code: str) -> str:
        code = language_code.strip()
        if not code:
            return ""
        if "-" in code and code in ASR_RESULT_LANGUAGE_TO_VENDOR_LG:
            return code
        return VENDOR_LG_TO_BCP47.get(code, code)

    @staticmethod
    def asr_result_language_from_vendor(
        message_data: dict[str, Any],
    ) -> str | None:
        """Map autominor word-level lg tags to a single BCP-47 language."""
        counts: Counter[str] = Counter()
        st = ((message_data.get("data") or {}).get("cn") or {}).get("st") or {}
        for rt in st.get("rt") or []:
            for ws in rt.get("ws") or []:
                for cw in ws.get("cw") or []:
                    lg = cw.get("lg")
                    word = str(cw.get("w") or "").strip()
                    if isinstance(lg, str) and lg.strip() and word:
                        counts[lg.strip()] += len(word)
        if not counts:
            return None
        dominant_lg, _ = counts.most_common(1)[0]
        return XfyunDialectASRConfig._map_language_to_bcp47(dominant_lg)

    def result_language_for_message(self, message_data: dict[str, Any]) -> str:
        """Choose asr_result.language for this vendor message."""
        vendor_language = self.asr_result_language_from_vendor(message_data)
        if self.auto_detect:
            return vendor_language or ""
        return self.language

    def update(self, params: Dict[str, Any]) -> None:
        """Update configuration with additional parameters."""
        for key, value in params.items():
            if hasattr(self, key):
                setattr(self, key, value)

    def to_json(self, sensitive_handling: bool = False) -> str:
        """Convert config to JSON string with optional sensitive data handling."""
        config_dict = self.model_dump()
        if sensitive_handling:
            if self.access_key_id:
                config_dict["access_key_id"] = encrypt(
                    config_dict["access_key_id"]
                )
            if self.access_key_secret:
                config_dict["access_key_secret"] = encrypt(
                    config_dict["access_key_secret"]
                )
            if self.app_id:
                config_dict["app_id"] = encrypt(config_dict["app_id"])
        if config_dict["params"]:
            for key, value in config_dict["params"].items():
                if key == "access_key_id":
                    config_dict["params"][key] = encrypt(value)
                if key == "access_key_secret":
                    config_dict["params"][key] = encrypt(value)
                if key == "app_id":
                    config_dict["params"][key] = encrypt(value)
        return str(config_dict)