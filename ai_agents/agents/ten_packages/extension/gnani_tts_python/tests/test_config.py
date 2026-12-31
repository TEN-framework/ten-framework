import pytest

from gnani_tts_python.config import GnaniTTSConfig


def test_raw_pcm_defaults_and_redaction():
    config = GnaniTTSConfig(api_key="secret-value")
    config.update_params()
    assert config.container == "raw"
    assert config.encoding == "pcm_s16le"
    assert "secret-value" not in config.to_str()


def test_wav_output_is_rejected():
    with pytest.raises(ValueError, match="container"):
        GnaniTTSConfig(api_key="key", container="wav").update_params()
