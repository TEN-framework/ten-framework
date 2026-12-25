"""Configuration tests for Spero TTS extension."""

from __future__ import annotations

import pytest
from spero_tts_python.config import SperoTTSConfig


def test_defaults_and_endpoint_resolution():
    config = SperoTTSConfig(params={"api_key": "spero-test-key"})
    config.update_params()
    config.validate()

    assert config.url == "https://api.spero.audio/v1/audio/speech"
    assert config.params["model"] == "spero-v1"
    assert config.params["voice"] == "spero-f1"
    assert config.params["response_format"] == "pcm"
    assert config.params["stream"] is True
    assert config.get_sample_rate() == 24000


def test_streaming_omits_speed_and_sample_rate():
    config = SperoTTSConfig(
        params={
            "api_key": "spero-test-key",
            "voice": "spero-m1",
            "stream": True,
            "speed": 1.05,
            "sample_rate": 16000,
        }
    )
    config.update_params()
    config.validate()

    assert "speed" not in config.params
    assert "sample_rate" not in config.params
    assert config.get_sample_rate() == 24000


def test_file_mode_preserves_speed_and_sample_rate():
    config = SperoTTSConfig(
        params={
            "api_key": "spero-test-key",
            "voice": "spero-m1",
            "stream": False,
            "response_format": "wav",
            "speed": 1.05,
            "sample_rate": 16000,
        }
    )
    config.update_params()
    config.validate()

    assert config.params["stream"] is False
    assert config.params["speed"] == 1.05
    assert config.params["sample_rate"] == 16000
    assert config.get_sample_rate() == 16000


def test_url_and_base_url_precedence():
    cfg_base = SperoTTSConfig(
        params={"api_key": "k", "base_url": "https://custom.spero.audio/v1/"}
    )
    cfg_base.update_params()
    assert cfg_base.url == "https://custom.spero.audio/v1/audio/speech"

    cfg_param_url = SperoTTSConfig(
        url="https://top.example/speech",
        params={
            "api_key": "k",
            "url": "https://params.example/speech",
            "base_url": "https://base.example/v1",
        },
    )
    cfg_param_url.update_params()
    assert cfg_param_url.url == "https://params.example/speech"
    assert "url" not in cfg_param_url.params
    assert "base_url" not in cfg_param_url.params


def test_update_params_is_idempotent():
    cfg = SperoTTSConfig(
        params={
            "api_key": "k",
            "base_url": "https://custom.spero.audio/v1",
            "zero_data_retention": True,
        }
    )
    cfg.update_params()
    cfg.update_params()
    assert cfg.url == "https://custom.spero.audio/v1/audio/speech"
    assert cfg.zero_data_retention is True


@pytest.mark.parametrize(
    "bad_params,match",
    [
        ({"api_key": ""}, "API key or Authorization header"),
        ({"api_key": "k", "model": "other-model"}, "Unsupported Spero TTS"),
        ({"api_key": "k", "voice": "unknown-voice"}, "Unsupported Spero TTS"),
        (
            {"api_key": "k", "stream": True, "response_format": "mp3"},
            "streaming response_format",
        ),
        (
            {"api_key": "k", "stream": False, "response_format": "aac"},
            "response_format",
        ),
        ({"api_key": "k", "stream": False, "speed": 1.5}, "speed"),
        ({"api_key": "k", "stream": False, "speed": 0.5}, "speed"),
        (
            {"api_key": "k", "stream": False, "sample_rate": 48000},
            "sample_rate",
        ),
    ],
)
def test_validation_rejects_invalid_params(bad_params, match):
    config = SperoTTSConfig(params=bad_params)
    config.update_params()
    with pytest.raises(ValueError, match=match):
        config.validate()


def test_to_str_masks_api_key_and_authorization_header():
    config = SperoTTSConfig(
        headers={"Authorization": "Bearer secret-header"},
        params={"api_key": "secret-param-key"},
    )
    config.update_params()
    rendered = config.to_str(sensitive_handling=True)

    assert "secret-header" not in rendered
    assert "secret-param-key" not in rendered
