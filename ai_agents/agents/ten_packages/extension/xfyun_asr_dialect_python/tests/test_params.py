import json

import pytest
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
        config={"params": {"max_alternatives": 3}},
        callback=None,
    )

    query = parse_qs(urlsplit(recognition._create_url()).query)

    assert query["max_alternatives"] == ["3"]
    assert query["appId"] == ["app"]
    assert query["accessKeyId"] == ["key-id"]


def test_extension_versions_are_bumped_together() -> None:
    extension_dir = Path(__file__).parent.parent
    manifest = json.loads((extension_dir / "manifest.json").read_text())
    pyproject = (extension_dir / "pyproject.toml").read_text()

    version = manifest["version"]
    assert f'version = "{version}"' in pyproject


class FakeWebSocket:
    def __init__(self):
        self.messages = []

    async def send(self, message):
        self.messages.append(message)


class FakeTenEnv:
    def log_debug(self, *args, **kwargs):
        del args, kwargs


@pytest.mark.asyncio
async def test_autodialect_hotwords_use_hot_word_message():
    recognition = XfyunWSRecognition(
        app_id="app",
        access_key_id="key-id",
        access_key_secret="secret",
        audio_timeline=None,
        ten_env=FakeTenEnv(),
        config={
            "lang": "autodialect",
            "params": {"hotWord": ["椰林滩|10", "早餐|8"]},
        },
        callback=None,
    )
    recognition.websocket = FakeWebSocket()
    await recognition._send_hotwords()
    assert recognition.websocket.messages == [
        '{"business": {"hotWord": "椰林滩,早餐"}}'
    ]


@pytest.mark.asyncio
async def test_autominor_pgs_hotwords_use_dhw_clas_with_language():
    recognition = XfyunWSRecognition(
        app_id="app",
        access_key_id="key-id",
        access_key_secret="secret",
        audio_timeline=None,
        ten_env=FakeTenEnv(),
        config={
            "lang": "autominor_pgs",
            "recognized_language": "cn,en",
            "params": {"dhw_clas": ["椰林滩|10", "breakfast|8"]},
        },
        callback=None,
    )
    recognition.websocket = FakeWebSocket()
    await recognition._send_hotwords()
    assert recognition.websocket.messages == [
        '{"business": {"dhw_clas": "cn-椰林滩,en-breakfast"}}'
    ]
