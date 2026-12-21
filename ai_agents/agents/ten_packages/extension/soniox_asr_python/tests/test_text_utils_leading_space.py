# ABOUTME: Unit tests for SentenceBoundaryDetector with Soniox-style leading-space tokens.
# ABOUTME: Contrasts trailing-sentence detection with and without a leading space.

import importlib.util
from pathlib import Path

_EXTENSION_ROOT = Path(__file__).resolve().parents[1]
_TEXT_UTILS_PATH = _EXTENSION_ROOT / "text_utils.py"
_spec = importlib.util.spec_from_file_location(
    "soniox_text_utils_under_test",
    _TEXT_UTILS_PATH,
)
assert _spec is not None and _spec.loader is not None
_text_utils = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_text_utils)
SentenceBoundaryDetector = _text_utils.SentenceBoundaryDetector

# Production-shaped subword tokens (tasklog vendor #91).
_DEFERRED_WITH_LEADING_SPACE = [
    " Welcome to China Daily",
    " Voice, seeing China and the world",
]
_FINAL_SUFFIX = [
    " from",
    " different",
    " pers",
    "p",
    "ectiv",
    "es.",
]
_COMPLETE_WITH_LEADING_SPACE = (
    " Welcome to China Daily Voice, seeing China and the world"
    " from different perspectives."
)
_COMPLETE_TRIMMED = _COMPLETE_WITH_LEADING_SPACE.lstrip()


def test_ends_with_boundary_leading_space_vs_trimmed() -> None:
    detector = SentenceBoundaryDetector()
    assert detector.ends_with_boundary(_COMPLETE_WITH_LEADING_SPACE, "en-US")
    assert detector.ends_with_boundary(_COMPLETE_TRIMMED, "en-US")


def test_split_at_last_complete_sentence_leading_space_vs_trimmed() -> None:
    detector = SentenceBoundaryDetector()
    with_leading = _DEFERRED_WITH_LEADING_SPACE + _FINAL_SUFFIX
    without_leading = [
        _DEFERRED_WITH_LEADING_SPACE[0].lstrip(),
        *_DEFERRED_WITH_LEADING_SPACE[1:],
        *_FINAL_SUFFIX,
    ]
    for tokens in (with_leading, without_leading):
        emit_len, defer_start = detector.split_at_last_complete_sentence(
            tokens,
            "en-US",
        )
        assert emit_len == len(tokens)
        assert defer_start == len(tokens)
    assert "".join(with_leading) == _COMPLETE_WITH_LEADING_SPACE
    assert "".join(without_leading[:emit_len]) == _COMPLETE_TRIMMED


if __name__ == "__main__":
    test_ends_with_boundary_leading_space_vs_trimmed()
    test_split_at_last_complete_sentence_leading_space_vs_trimmed()
    print("test_text_utils_leading_space: ok")
