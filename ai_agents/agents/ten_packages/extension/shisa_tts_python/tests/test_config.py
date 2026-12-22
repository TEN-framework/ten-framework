#
# This file is part of TEN Framework, an open source project.
# Licensed under the Apache License, Version 2.0.
# See the LICENSE file for more information.
#
import pytest

from ..config import DEFAULT_URL, DEFAULT_VOICE_ID, ShisaTTSConfig


def make(**kwargs) -> ShisaTTSConfig:
    config = ShisaTTSConfig(**kwargs)
    config.update_params()
    return config


def test_defaults_target_streaming_pcm_on_shisa():
    config = make(params={"api_key": "shsk:secret"})
    config.validate_config()
    assert config.url == DEFAULT_URL == "wss://api.shisa.ai/ws/tts/realtime"
    assert config.sample_rate == 24000
    assert config.session_update() == {
        "type": "session.update",
        "id": "cfg",
        "session": {
            "voice_id": DEFAULT_VOICE_ID,
            "format": "pcm",
            "audio_transport": "binary",
        },
    }
    assert config.auth_headers() == {"Authorization": "Bearer shsk:secret"}


@pytest.mark.parametrize(
    "kwargs,expected",
    [
        (
            {
                "url": "wss://top.test/ws/tts/realtime",
                "params": {
                    "url": "wss://nested.test/x",
                    "base_url": "wss://base.test",
                },
            },
            "wss://top.test/ws/tts/realtime",
        ),
        (
            {
                "params": {
                    "url": "wss://nested.test/x",
                    "base_url": "wss://base.test",
                }
            },
            "wss://nested.test/x",
        ),
        (
            {"params": {"base_url": "wss://base.test/"}},
            "wss://base.test/ws/tts/realtime",
        ),
    ],
)
def test_endpoint_precedence_and_endpoint_keys_leave_the_session(
    kwargs, expected
):
    kwargs["params"]["api_key"] = "shsk:secret"
    config = make(**kwargs)
    assert config.url == expected
    session = config.session_update()["session"]
    for key in ("url", "base_url", "api_key"):
        assert key not in session


@pytest.mark.parametrize("rate", [None, 0, "0", 24000])
def test_default_rate_is_not_sent_to_fixed_rate_voices(rate):
    params = {"api_key": "k"}
    if rate is not None:
        params["sample_rate"] = rate
    config = make(params=params)
    assert config.sample_rate == 24000
    assert "sample_rate" not in config.session_update()["session"]


def test_override_rate_is_sent_and_declared():
    config = make(params={"api_key": "k", "sample_rate": "16000"})
    assert config.sample_rate == 16000
    assert config.session_update()["session"]["sample_rate"] == 16000


def test_extension_owned_fields_cannot_be_overridden():
    config = make(
        params={
            "api_key": "k",
            "format": "mp3",
            "audio_transport": "base64_json",
            "temperature": 0.3,
        }
    )
    session = config.session_update()["session"]
    assert session["format"] == "pcm"
    assert session["audio_transport"] == "binary"
    assert session["temperature"] == 0.3


@pytest.mark.parametrize(
    "rate", [True, 16000.5, float("nan"), -16000, 100, 96000, "fast"]
)
def test_bad_sample_rates_are_rejected(rate):
    with pytest.raises(ValueError, match="sample_rate"):
        make(params={"api_key": "k", "sample_rate": rate})


@pytest.mark.parametrize("value", [True, float("inf"), -1, "warm"])
def test_bad_temperature_is_rejected(value):
    with pytest.raises(ValueError, match="temperature"):
        make(params={"api_key": "k", "temperature": value})


@pytest.mark.parametrize(
    "kwargs,message",
    [
        ({"params": {}}, "api_key"),
        (
            {"url": "wss://user:pw@api.test/ws", "params": {"api_key": "k"}},
            "credentials",
        ),
        (
            {"url": "wss://api.test/ws?key=x", "params": {"api_key": "k"}},
            "query",
        ),
        ({"url": "https://api.test/tts", "params": {"api_key": "k"}}, "ws://"),
    ],
)
def test_invalid_config_is_rejected(kwargs, message):
    config = make(**kwargs)
    with pytest.raises(ValueError, match=message):
        config.validate_config()


def test_explicit_authorization_header_wins():
    config = make(
        headers={"Authorization": "Bearer shsk:header"},
        params={"api_key": "shsk:param"},
    )
    config.validate_config()
    assert config.auth_headers()["Authorization"] == "Bearer shsk:header"


def test_to_str_redacts_key_header_and_url_secrets():
    config = make(
        url="wss://user:pw@api.test/ws?token=abc#frag",
        headers={"Authorization": "Bearer shsk:header-secret"},
        params={"api_key": "shsk:param-secret"},
    )
    text = config.to_str()
    for secret in ("param-secret", "header-secret", "pw", "token=abc", "frag"):
        assert secret not in text
    assert "api.test/ws" in text
