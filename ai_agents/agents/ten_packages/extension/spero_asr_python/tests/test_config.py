"""Configuration tests for Spero ASR extension."""

from __future__ import annotations

from urllib.parse import parse_qs, urlparse

import pytest
from spero_asr_python.config import SperoASRConfig


def test_defaults_and_websocket_url():
    config = SperoASRConfig(params={"api_key": "test-spero-key"})
    config.apply_defaults()
    config.validate_config()

    url = config.get_websocket_url()
    parsed = urlparse(url)
    query = parse_qs(parsed.query)

    assert parsed.scheme == "wss"
    assert parsed.netloc == "api.spero.audio"
    assert parsed.path == "/v1/audio/stream"
    assert "api_key" not in query
    assert "test-spero-key" not in url
    assert query["model"] == ["odesa-1-pro"]
    assert query["language"] == ["en"]
    assert query["smart_format"] == ["true"]
    assert query["transcription_mode"] == ["verbatim"]
    assert query["vad_silence_ms"] == ["600"]
    assert query["partial_ms"] == ["320"]
    assert query["vad_rms"] == ["0.012"]
    assert query["max_turn_s"] == ["16.0"]


def test_base_url_normalization_from_https():
    config = SperoASRConfig(
        params={
            "api_key": "test-spero-key",
            "base_url": "https://custom.spero.audio/v1/",
            "model": "odesa-1-fast",
            "language": "auto",
            "smart_format": False,
            "transcription_mode": "clean",
        }
    )
    config.apply_defaults()
    config.validate_config()

    url = config.get_websocket_url()
    assert url.startswith("wss://custom.spero.audio/v1/audio/stream?")
    query = parse_qs(urlparse(url).query)
    assert query["model"] == ["odesa-1-fast"]
    assert query["language"] == ["auto"]
    assert query["smart_format"] == ["false"]
    assert query["transcription_mode"] == ["clean"]


def test_headers_bearer_and_zero_data_retention():
    config = SperoASRConfig(
        params={"api_key": "test-spero-key", "zero_data_retention": True}
    )
    config.apply_defaults()

    headers = config.get_headers()
    assert headers["Authorization"] == "Bearer test-spero-key"
    assert headers["X-Data-Retention"] == "zero"


@pytest.mark.parametrize(
    "bad_params,match",
    [
        ({"api_key": ""}, "API key"),
        ({"api_key": "k", "model": "unknown-model"}, "Unsupported Spero STT"),
        (
            {"api_key": "k", "transcription_mode": "invalid"},
            "transcription_mode",
        ),
        ({"api_key": "k", "sample_rate": 24000}, "sample_rate"),
        ({"api_key": "k", "vad_silence_ms": 100}, "vad_silence_ms"),
        ({"api_key": "k", "vad_silence_ms": 5000}, "vad_silence_ms"),
        ({"api_key": "k", "partial_ms": 50}, "partial_ms"),
        ({"api_key": "k", "vad_rms": 0.5}, "vad_rms"),
        ({"api_key": "k", "max_turn_s": 60.0}, "max_turn_s"),
    ],
)
def test_validation_rejects_invalid_params(bad_params, match):
    config = SperoASRConfig(params=bad_params)
    config.apply_defaults()
    with pytest.raises(ValueError, match=match):
        config.validate_config()


def test_to_json_masks_sensitive_fields():
    config = SperoASRConfig(
        headers={"Authorization": "Bearer header-secret"},
        params={"api_key": "spero-secret-value", "model": "odesa-1-mini"},
    )
    config.apply_defaults()
    rendered = config.to_json(sensitive_handling=True)

    assert "spero-secret-value" not in rendered
    assert "header-secret" not in rendered
    assert "odesa-1-mini" in rendered


def test_normalized_language():
    config = SperoASRConfig(params={"api_key": "k", "language": "en"})
    config.apply_defaults()
    assert config.normalized_language == "en-US"

    auto_cfg = SperoASRConfig(params={"api_key": "k", "language": "auto"})
    auto_cfg.apply_defaults()
    assert auto_cfg.normalized_language == "auto"
