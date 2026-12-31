import json
from pathlib import Path

import pytest

import aniwaffle_tts_python
from aniwaffle_tts_python import config as config_module
from aniwaffle_tts_python.config import AniwaffleTTSConfig, config_error

ROOT = Path(aniwaffle_tts_python.__file__).parent
MANIFEST = json.loads((ROOT / "manifest.json").read_text())
KEY = "awp_test_0123456789"


def load(**properties):
    properties["params"] = {"api_key": KEY, **properties.get("params", {})}
    config = AniwaffleTTSConfig(**properties)
    config.update_params()
    config.validate_params()
    return config


def test_defaults():
    config = load()
    assert config.url == "wss://aniwaffle.com/v1/tts/stream"
    assert config.request() == {
        "model": "waffle:0.1-flash-preview",
        "voice_id": "builtin_voice_068",
        "output_format": "pcm_24000",
    }
    assert config.params.max_request_chars == 500


def test_request_options_and_values_from_the_environment():
    config = load(
        params={
            "sample_rate": "48000",
            "max_request_chars": "2000",
            "model": "",
            "realtime": True,
        }
    )
    assert config.params.max_request_chars == 2000
    assert config.request() == {
        "model": "waffle:0.1-flash-preview",
        "voice_id": "builtin_voice_068",
        "output_format": "pcm_48000",
        "realtime": True,
    }


@pytest.mark.parametrize(
    "properties,url",
    [
        (
            {"params": {"base_url": "https://jp.aniwaffle.com/"}},
            "wss://jp.aniwaffle.com/v1/tts/stream",
        ),
        (
            {"url": "wss://a.test/x", "params": {"url": "wss://b.test"}},
            "wss://a.test/x",
        ),
        (
            {"params": {"url": "HTTPS://b.test/Xy", "base_url": "wss://c"}},
            "wss://b.test/Xy",
        ),
        ({"params": {"url": "http://127.0.0.1:80/x"}}, "ws://127.0.0.1:80/x"),
    ],
)
def test_address_precedence(properties, url):
    # Only the scheme may change its case.
    scheme, rest = load(**properties).url.split(":", 1)
    assert f"{scheme.lower()}:{rest}" == url


@pytest.mark.parametrize(
    "params",
    [
        {"api_key": ""},
        *({"api_key": key} for key in ("a b", "ab\n", "ab\0", "ké", "a\u200b")),
        {"sample_rate": 16000},
        {"sample_rate": "fast"},
        {"max_request_chars": 99},
        {"max_request_chars": 20001},
        {"model": 5},
        # Unknown names, and names in the wrong place.
        {"speed": 1.2},
        {"language": "ja"},
        {"context_id": "c"},
        {"output_format": "pcm_24000"},
        {"params": {"speed": 1}},
        {"url": "ftp://a.test"},
        {"url": "ws://a.test"},
        {"url": "http://aniwaffle.com/v1/tts/stream"},
        {"url": "wss://user:secret@a.test"},
        {"url": "wss://a.test/?token=secret"},
        {"url": "wss://a.test:secret/"},
        {"url": "wss://[secret/"},
        {"url": "wss:///secret"},
    ],
)
def test_invalid_settings_are_refused_without_quoting_them(params):
    with pytest.raises(ValueError) as caught:
        load(params=params)
    message = config_error(caught.value)
    assert "secret" not in message and KEY not in message
    assert (
        len(params.get("api_key", "")) < 2 or params["api_key"] not in message
    )


@pytest.mark.parametrize(
    "url,trusted",
    [
        ("wss://aniwaffle.com/v1/tts/stream", True),
        ("wss://jp.aniwaffle.com:443/v1/tts/stream", True),
        ("wss://aniwaffle.com:8443/", False),
        ("wss://aniwaffle.com.evil.test/", False),
        ("wss://www.aniwaffle.com/", False),
        ("ws://127.0.0.1:9/", False),
    ],
)
def test_environment_key_and_client_name_go_only_to_aniwaffle(
    monkeypatch, url, trusted
):
    """The default key never reaches another host; a key given for it does."""
    headers = load(url=url).headers()
    assert headers["Authorization"] == f"Bearer {KEY}"
    name = f"ten/{MANIFEST['version']}"
    assert headers.get("X-Aniwaffle-Client") == (name if trusted else None)
    assert name == "ten/0.1.0"

    monkeypatch.setenv("ANIWAFFLE_API_KEY", KEY)
    if trusted:
        assert load(url=url).headers() == headers
    else:
        with pytest.raises(ValueError, match="only sent to aniwaffle.com"):
            load(url=url)


def test_the_key_is_in_no_representation_of_the_configuration():
    config = load()
    for text in (
        repr(config),
        str(config),
        str(config.model_dump()),
        config.model_dump_json(),
        config.to_str(),
    ):
        assert KEY not in text and KEY[:6] not in text and KEY[-4:] not in text
    assert json.loads(config.to_str()) == {
        "host": "aniwaffle.com",
        "model": "waffle:0.1-flash-preview",
        "voice_id": "builtin_voice_068",
        "sample_rate": 24000,
        "max_request_chars": 500,
        "dump": False,
    }


def test_package_registers_and_declares_what_it_reads():
    from ten_runtime.addon_manager import _AddonManager

    assert MANIFEST["name"] == ROOT.name
    assert callable(_AddonManager._registry[MANIFEST["name"]])
    assert (
        f'version = "{MANIFEST["version"]}"'
        in (ROOT / "pyproject.toml").read_text()
    )
    (interface,) = MANIFEST["api"]["interface"]
    assert interface["import_uri"].endswith("/tts-interface.json")

    properties = MANIFEST["api"]["property"]["properties"]
    params = properties["params"]["properties"]
    assert set(properties) == set(AniwaffleTTSConfig.model_fields)
    assert set(params) == set(config_module.Params.model_fields)
    for path in [ROOT / "property.json", *(ROOT / "tests/configs").iterdir()]:
        values = json.loads(path.read_text())
        assert set(values) <= set(properties)
        assert set(values["params"]) <= set(params)
