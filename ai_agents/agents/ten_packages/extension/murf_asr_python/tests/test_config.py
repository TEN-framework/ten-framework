import pytest

from murf_asr_python.config import MurfASRConfig
from murf_asr_python.extension import _normalize_language


def test_defaults_and_redaction():
    config = MurfASRConfig(api_key="secret-value")
    config.update_params()
    assert config.model == "finch_indic_1.0"
    assert config.frame_duration_ms == 20
    assert "secret-value" not in config.to_str()


def test_invalid_commit_mode_is_rejected():
    with pytest.raises(ValueError, match="commit_mode"):
        MurfASRConfig(api_key="key", commit_mode="invalid").update_params()


def test_normalizes_configured_english_fallback():
    assert _normalize_language("en") == "en-US"
    assert _normalize_language("en_IN") == "en-US"
