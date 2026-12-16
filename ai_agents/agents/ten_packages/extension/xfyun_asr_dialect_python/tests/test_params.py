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
async def test_session_hotwords_are_sent_as_xfyun_text_message():
    recognition = XfyunWSRecognition(
        app_id="app",
        access_key_id="key-id",
        access_key_secret="secret",
        audio_timeline=None,
        ten_env=FakeTenEnv(),
        config={"params": {"dhw_clas": "cn-椰林滩,cn-早餐"}},
        callback=None,
    )
    recognition.websocket = FakeWebSocket()

    await recognition._send_hotwords()

    assert recognition.websocket.messages == [
        '{"business": {"dhw_clas": "cn-椰林滩,cn-早餐"}}'
    ]
