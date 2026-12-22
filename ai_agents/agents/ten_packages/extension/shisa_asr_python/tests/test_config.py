#
# This file is part of TEN Framework, an open source project.
# Licensed under the Apache License, Version 2.0.
# See the LICENSE file for more information.
#
import json

import pytest

from ..config import ShisaASRConfig, normalize_language


def make(**params) -> ShisaASRConfig:
    config = ShisaASRConfig(params={"api_key": "shsk:secret", **params})
    config.update(config.params)
    return config


def test_fixed_language_session_update_matches_the_protocol():
    config = make(language="ja-JP", hotwords=["シーサー", "Shisa AI"])
    config.validate_config()
    assert config.session_update() == {
        "type": "session.update",
        "session": {
            "input_audio_format": "pcm_s16le",
            "sample_rate": 16000,
            "channels": 1,
            "language": "ja",
            "hotwords": ["シーサー", "Shisa AI"],
        },
    }


def test_auto_language_sends_detection_settings():
    config = make(
        language="auto",
        default_language="en-US",
        language_detection_mode="utterance",
        hotwords_by_language={"ja": ["シーサー"], "en": ["Shisa AI"]},
    )
    config.validate_config()
    session = config.session_update()["session"]
    assert session["language"] == "auto"
    assert session["default_language"] == "en"
    assert session["language_detection_mode"] == "utterance"
    assert session["hotwords_by_language"] == {
        "ja": ["シーサー"],
        "en": ["Shisa AI"],
    }


@pytest.mark.parametrize(
    "value,expected",
    [("en-US", "en"), ("zh_CN", "zh"), ("JA", "ja"), ("auto", "auto")],
)
def test_language_normalization(value, expected):
    assert normalize_language(value) == expected


@pytest.mark.parametrize(
    "params,message",
    [
        ({"api_key": ""}, "api_key"),
        ({"language": "fr"}, "language"),
        ({"sample_rate": 8000}, "16000"),
        ({"url": "https://api.shisa.ai/ws"}, "ws://"),
        ({"url": "wss://u:p@api.shisa.ai/ws"}, "credentials"),
        ({"url": "wss://api.shisa.ai/ws?token=x"}, "query"),
        ({"hotwords": ["dup", "DUP"]}, "unique"),
        ({"hotwords": [" padded"]}, "whitespace"),
        ({"hotwords": ["x" * 101]}, "1-100"),
        ({"hotwords": [str(i) for i in range(51)]}, "at most 50"),
        ({"hotwords_by_language": {"JA": ["a"]}}, "lowercase"),
        ({"language": "auto", "language_detection_mode": "x"}, "detection"),
        ({"finalize_timeout_ms": 10}, "finalize_timeout_ms"),
    ],
)
def test_invalid_config_is_rejected(params, message):
    config = make(**params)
    with pytest.raises(ValueError, match=message):
        config.validate_config()


def test_to_str_redacts_key_and_url_secrets():
    config = ShisaASRConfig(
        params={"api_key": "shsk:secret-value"},
        url="wss://user:pw@api.shisa.ai/ws/asr/realtime?token=t#f",
    )
    config.update(config.params)
    text = config.to_str()
    data = json.loads(text)
    assert "secret-value" not in text
    assert "pw" not in data["url"] and "token" not in data["url"]
    assert data["url"] == "wss://api.shisa.ai/ws/asr/realtime"
