#
# This file is part of TEN Framework, an open source project.
# Licensed under the Apache License, Version 2.0.
# See the LICENSE file for more information.
#
# pylint: disable=unused-argument
import asyncio
import json
import math
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from ten_runtime import (
    Cmd,
    CmdResult,
    ExtensionTester,
    StatusCode,
    TenEnvTester,
    TenError,
)

from yoob_tts_python.config import YoobTTSConfig
from yoob_tts_python.yoob_tts import YoobTTSClient


def _body_for(params: dict) -> dict:
    """The JSON body the real client posts for `params`."""
    config = YoobTTSConfig(params=params)
    config.update_params()
    config.validate()
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["auth"] = request.headers.get("Authorization")
        seen["body"] = json.loads(request.content)
        return httpx.Response(200, content=b"\x00\x00" * 10)

    client = YoobTTSClient(config, MagicMock())
    client.client = httpx.AsyncClient(transport=httpx.MockTransport(handler))

    async def _run():
        return [item async for item in client.get("Hello there", "r1")]

    asyncio.run(_run())
    return seen


def test_defaults_map_to_the_request():
    seen = _body_for({"api_key": "k"})
    assert seen["url"] == "https://tts-api.yoob.com/v1/audio/speech"
    assert seen["auth"] == "Bearer k"
    assert seen["body"] == {
        "model": "yoob-tts-1",
        "voice": "w1243",
        "quality": "best",
        "input": "Hello there",
        "stream": True,
        "response_format": "pcm",
    }


def test_custom_settings_and_free_form_params_pass_through():
    seen = _body_for(
        {
            "api_key": "k",
            "base_url": "https://example.test/v1/",
            "voice": "w0744",
            "quality": "fast",
            "instructions": "warm voice, softly spoken",
            "speed": 1.25,
            "seed": 7,
            "pick": "expressive",
        }
    )
    assert seen["url"] == "https://example.test/v1/audio/speech"
    body = seen["body"]
    assert body["voice"] == "w0744"
    assert body["quality"] == "fast"
    assert body["instructions"] == "warm voice, softly spoken"
    assert body["speed"] == 1.25
    assert body["seed"] == 7
    assert body["pick"] == "expressive"


def test_framework_fields_never_reach_the_payload():
    seen = _body_for(
        {
            "api_key": "secret-key",
            "base_url": "https://example.test/v1",
            "input": "not this",
            "text": "nor this",
            "stream": False,
            "response_format": "wav",
        }
    )
    body = seen["body"]
    assert "api_key" not in body
    assert "base_url" not in body
    assert "text" not in body
    assert body["input"] == "Hello there"
    assert body["stream"] is True
    assert body["response_format"] == "pcm"
    assert "secret-key" not in json.dumps(body)


@pytest.mark.parametrize(
    "params",
    [
        {"api_key": "", "voice": "w1243"},
        {"api_key": "k", "speed": 0.1},
        {"api_key": "k", "speed": 2.5},
        {"api_key": "k", "speed": math.inf},
        {"api_key": "k", "speed": math.nan},
        {"api_key": "k", "speed": True},
        {"api_key": "k", "speed": "fast"},
    ],
)
def test_invalid_settings_fail_before_a_request(params):
    config = YoobTTSConfig(params=params)
    with pytest.raises(ValueError):
        config.update_params()
        config.validate()


# ================ test params passthrough ================
class ExtensionTesterForPassthrough(ExtensionTester):
    """Starts and stops, so the client constructor call can be checked."""

    def check_hello(self, ten_env: TenEnvTester, result: CmdResult | None):
        if result is None:
            ten_env.stop_test(TenError(1, "CmdResult is None"))
            return
        if result.get_status_code() == StatusCode.OK:
            ten_env.stop_test()

    def on_start(self, ten_env_tester: TenEnvTester) -> None:
        ten_env_tester.send_cmd(
            Cmd.create("hello_world"),
            lambda ten_env, result, _: self.check_hello(ten_env, result),
        )
        ten_env_tester.on_start_done()


@patch("yoob_tts_python.extension.YoobTTSClient")
def test_params_passthrough(MockYoobTTSClient):
    """Configured params reach the client, with the defaults filled in."""
    mock_instance = MockYoobTTSClient.return_value
    mock_instance.clean = AsyncMock()

    real_config = {
        "params": {
            "api_key": "test_api_key",
            "voice": "w0744",
            "instructions": "calm",
        },
    }

    tester = ExtensionTesterForPassthrough()
    tester.set_test_mode_single("yoob_tts_python", json.dumps(real_config))
    tester.run()

    MockYoobTTSClient.assert_called_once()
    _, call_kwargs = MockYoobTTSClient.call_args
    assert call_kwargs["config"].params == {
        "api_key": "test_api_key",
        "voice": "w0744",
        "instructions": "calm",
        "model": "yoob-tts-1",
        "quality": "best",
        # From property.json.
        "base_url": "https://tts-api.yoob.com/v1",
    }
