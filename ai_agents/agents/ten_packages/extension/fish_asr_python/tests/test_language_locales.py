import pytest

from ..language_locales import FISH_LANGUAGE_LOCALES, map_fish_language_code

# 29 ISO 639-1 codes returned as language_code on Fish realtime events.
FISH_DETECTED_LANGUAGE_CODES = (
    "ar",
    "zh",
    "cs",
    "da",
    "nl",
    "en",
    "fi",
    "fr",
    "de",
    "el",
    "hi",
    "hu",
    "id",
    "it",
    "ja",
    "ko",
    "mk",
    "ms",
    "fa",
    "pl",
    "pt",
    "ro",
    "ru",
    "es",
    "sv",
    "tl",
    "th",
    "tr",
    "vi",
)


@pytest.mark.parametrize("code", FISH_DETECTED_LANGUAGE_CODES)
def test_detected_language_codes_have_bcp47_locale(code: str):
    assert code in FISH_LANGUAGE_LOCALES
    assert map_fish_language_code(code) == FISH_LANGUAGE_LOCALES[code]


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("en", "en-US"),
        ("en_US", "en-US"),
        ("ja-JP", "ja-JP"),
        ("yue", "zh-HK"),
        ("tl", "fil-PH"),
        (None, ""),
        ("", ""),
    ],
)
def test_map_fish_language_code(raw: str | None, expected: str):
    assert map_fish_language_code(raw) == expected
