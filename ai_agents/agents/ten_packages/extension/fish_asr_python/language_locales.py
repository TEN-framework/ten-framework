"""Map Fish Audio ISO 639-1 codes to BCP-47 locales for TEN asr_result.language.

Fish realtime events expose ``language_code`` on ``draft``, ``eager_end_of_turn``,
and ``committed`` using one of 29 detected codes. ``transcribe-stream-2``
``language_hints`` accept 52 codes (plus BCP-47 aliases such as ``zh-HK`` /
``yue``). See the Language section of the realtime WebSocket reference.
"""

from __future__ import annotations

# Keys are lowercase ISO 639-1 (and ``yue``) codes from Fish Audio docs.
FISH_LANGUAGE_LOCALES: dict[str, str] = {
    # 29 detected event codes
    "ar": "ar-SA",
    "cs": "cs-CZ",
    "da": "da-DK",
    "de": "de-DE",
    "el": "el-GR",
    "en": "en-US",
    "es": "es-ES",
    "fa": "fa-IR",
    "fi": "fi-FI",
    "fr": "fr-FR",
    "hi": "hi-IN",
    "hu": "hu-HU",
    "id": "id-ID",
    "it": "it-IT",
    "ja": "ja-JP",
    "ko": "ko-KR",
    "mk": "mk-MK",
    "ms": "ms-MY",
    "nl": "nl-NL",
    "pl": "pl-PL",
    "pt": "pt-BR",
    "ro": "ro-RO",
    "ru": "ru-RU",
    "sv": "sv-SE",
    "th": "th-TH",
    "tl": "fil-PH",
    "tr": "tr-TR",
    "vi": "vi-VN",
    "zh": "zh-CN",
    # stream-2 language_hints (not returned as language_code today)
    "as": "as-IN",
    "az": "az-AZ",
    "bn": "bn-BD",
    "bs": "bs-BA",
    "gu": "gu-IN",
    "he": "he-IL",
    "hr": "hr-HR",
    "hy": "hy-AM",
    "jv": "jv-ID",
    "kk": "kk-KZ",
    "kn": "kn-IN",
    "lv": "lv-LV",
    "ml": "ml-IN",
    "mr": "mr-IN",
    "ne": "ne-NP",
    "or": "or-IN",
    "pa": "pa-IN",
    "ps": "ps-AF",
    "sk": "sk-SK",
    "sr": "sr-RS",
    "sw": "sw-KE",
    "ta": "ta-IN",
    "te": "te-IN",
    "uk": "uk-UA",
    "ur": "ur-PK",
    "uz": "uz-UZ",
    "yue": "zh-HK",
}


def map_fish_language_code(language_code: str | None) -> str:
    if not language_code:
        return ""
    normalized = language_code.strip().replace("_", "-")
    lower = normalized.lower()
    mapped = FISH_LANGUAGE_LOCALES.get(lower)
    if mapped is not None:
        return mapped
    base = lower.split("-", 1)[0]
    return FISH_LANGUAGE_LOCALES.get(base, normalized)
