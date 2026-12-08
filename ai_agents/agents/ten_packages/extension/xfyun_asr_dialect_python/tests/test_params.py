import json
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from ten_packages.extension.xfyun_asr_dialect_python.recognition import (
    XfyunWSRecognition,
)


def test_params_are_forwarded_to_signed_request() -> None:
    recognition = XfyunWSRecognition(
        app_id="app",
        access_key_id="key-id",
        access_key_secret="secret",
        audio_timeline=None,
        ten_env=None,
        config={
            "params": {
                "hotword": "customer service",
                "max_alternatives": 3,
                "app_id": "must-not-leak",
                "host": "must-not-leak",
            }
        },
        callback=None,
    )

    query = parse_qs(urlsplit(recognition._create_url()).query)

    assert query["hotword"] == ["customer service"]
    assert query["max_alternatives"] == ["3"]
    assert query["appId"] == ["app"]
    assert query["accessKeyId"] == ["key-id"]
    assert "app_id" not in query
    assert "host" not in query


def test_extension_versions_are_bumped_together() -> None:
    extension_dir = Path(__file__).parent.parent
    manifest = json.loads((extension_dir / "manifest.json").read_text())
    pyproject = (extension_dir / "pyproject.toml").read_text()

    version = manifest["version"]
    assert f'version = "{version}"' in pyproject


def test_empty_recognized_language_selects_auto_mode() -> None:
    from ten_packages.extension.xfyun_asr_dialect_python.config import (
        XfyunDialectASRConfig,
    )

    config = XfyunDialectASRConfig(
        lang="autominor_pgs",
        recognized_language="",
    )
    assert config.auto_detect is True
