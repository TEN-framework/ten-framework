import pytest

from gnani_asr_python.config import GnaniASRConfig


def test_defaults_and_redaction():
    config = GnaniASRConfig(api_key="secret-value")
    config.update_params()
    assert config.sample_rate == 16000
    assert "secret-value" not in config.to_str()


def test_invalid_sample_rate_is_rejected():
    with pytest.raises(ValueError, match="sample_rate"):
        GnaniASRConfig(api_key="key", sample_rate=22050).update_params()
