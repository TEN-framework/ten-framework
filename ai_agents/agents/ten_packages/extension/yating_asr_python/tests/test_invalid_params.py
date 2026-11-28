import pytest

from yating_asr_python.config import YatingASRConfig, safe_error


@pytest.mark.parametrize(
    "params,match",
    [
        ({"api_key": ""}, "api_key"),
        ({"api_key": "x", "pipeline": "unknown"}, "pipeline"),
        (
            {
                "api_key": "x",
                "pipeline": "asr-zh-tw-std",
                "language": "en-US",
            },
            "language",
        ),
        ({"api_key": "x", "chunk_size_bytes": 1998}, "exactly 2000"),
        ({"api_key": "x", "finalize_timeout_ms": 0}, "greater"),
        ({"api_key": "x", "max_reconnect_attempts": -1}, "negative"),
    ],
)
def test_invalid_params_fail_before_any_transport(params, match):
    config = YatingASRConfig(params=params)
    with pytest.raises(ValueError, match=match):
        config.update_params()


def test_endpoint_query_and_credentials_are_rejected_and_redacted():
    config = YatingASRConfig(
        params={
            "api_key": "secret",
            "token_url": "https://u:p@x.test/t?token=abc",
        }
    )
    with pytest.raises(ValueError) as caught:
        config.update_params()
    message = safe_error(caught.value)
    assert "secret" not in message
    assert "abc" not in message
