#
# This file is part of TEN Framework, an open source project.
# Licensed under the Apache License, Version 2.0.
# See the LICENSE file for more information.
#
# pylint: disable=protected-access,unused-argument
import asyncio
import json
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from ten_runtime import Data, ExtensionTester, TenEnvTester
from ten_ai_base.struct import TTS2HttpResponseEventType as Event
from ten_ai_base.struct import TTSTextInput

from yoob_tts_python.config import YoobTTSConfig
from yoob_tts_python.yoob_tts import YoobTTSClient


def _config(**params) -> YoobTTSConfig:
    config = YoobTTSConfig(params={"api_key": "yoob-test-key", **params})
    config.update_params()
    return config


def test_config_defaults_body_and_redaction():
    config = _config(instructions="warm", speed="1.1", base_url="http://x/v1/")
    config.validate()
    assert config.endpoint == "http://x/v1/audio/speech"
    body = config.request_body("Hello")
    assert body == {
        "model": "yoob-tts-1",
        "voice": "w1243",
        "quality": "best",
        "instructions": "warm",
        "speed": 1.1,
        "input": "Hello",
        "stream": True,
        "response_format": "pcm",
    }
    assert "yoob-test-key" not in config.to_str()


def test_config_validation():
    with pytest.raises(ValueError):
        YoobTTSConfig(params={"voice": "w1243"}).validate()
    with pytest.raises(ValueError):
        _config(speed=3.0).validate()


def _client(handler, **params) -> YoobTTSClient:
    client = YoobTTSClient(_config(**params), MagicMock())
    client.client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return client


async def _collect(client, text="Hello there", request_id="r1"):
    return [item async for item in client.get(text, request_id)]


def test_streams_pcm_and_keeps_samples_whole():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["auth"] = request.headers["Authorization"]
        seen["body"] = json.loads(request.content)
        # An odd-length first chunk: its last byte belongs to the next sample.
        return httpx.Response(
            200,
            headers={
                "content-type": "audio/pcm",
                "x-yoob-sample-rate": "48000",
            },
            stream=httpx.ByteStream(b"\x01\x02\x03"),
        )

    outputs = asyncio.run(_collect(_client(handler)))
    assert seen["auth"] == "Bearer yoob-test-key"
    assert seen["body"]["input"] == "Hello there"
    assert seen["body"]["stream"] is True
    assert seen["body"]["response_format"] == "pcm"
    assert outputs == [(b"\x01\x02", Event.RESPONSE), (None, Event.END)]


def test_empty_text_ends_without_a_request():
    handler = MagicMock()
    outputs = asyncio.run(_collect(_client(handler), text="   "))
    assert outputs == [(None, Event.END)]
    handler.assert_not_called()


def test_invalid_key_is_reported_as_invalid_key():
    def handler(request):
        return httpx.Response(
            401,
            json={
                "error": {
                    "message": "Incorrect API key provided.",
                    "code": "invalid_api_key",
                }
            },
        )

    outputs = asyncio.run(_collect(_client(handler)))
    assert len(outputs) == 1
    message, event = outputs[0]
    assert event == Event.INVALID_KEY_ERROR
    assert b"invalid_api_key" in message
    assert b"yoob-test-key" not in message


def test_other_errors_are_non_fatal():
    def handler(request):
        return httpx.Response(
            400,
            json={"error": {"message": "bad voice", "code": "voice_not_found"}},
        )

    outputs = asyncio.run(_collect(_client(handler)))
    assert outputs[0][1] == Event.ERROR
    assert b"voice_not_found" in outputs[0][0]


def test_transport_error_is_non_fatal():
    def handler(request):
        raise httpx.ConnectError("refused")

    outputs = asyncio.run(_collect(_client(handler)))
    assert outputs == [(b"refused", Event.ERROR)]


def test_cancel_stops_the_stream():
    class Chunks(httpx.AsyncByteStream):
        def __init__(self, client_ref):
            self.client_ref = client_ref

        async def __aiter__(self):
            yield b"\x00\x00" * 10
            await self.client_ref[0].cancel()
            yield b"\x00\x00" * 10

    ref = []

    def handler(request):
        return httpx.Response(200, stream=Chunks(ref))

    client = _client(handler)
    ref.append(client)
    outputs = asyncio.run(_collect(client))
    assert outputs == [(b"\x00\x00" * 10, Event.RESPONSE), (None, Event.FLUSH)]


# ================ extension event order ================
class ExtensionTesterBasic(ExtensionTester):
    def __init__(self):
        super().__init__()
        self.events: list[str] = []
        self.audio_bytes = 0
        self.sample_rate = 0
        self.audio_end_reason = None

    def on_start(self, ten_env_tester: TenEnvTester) -> None:
        tts_input = TTSTextInput(
            request_id="tts_request_1",
            text="Hello from Yoob.",
            text_input_end=True,
        )
        data = Data.create("tts_text_input")
        data.set_property_from_json(None, tts_input.model_dump_json())
        ten_env_tester.send_data(data)
        ten_env_tester.on_start_done()

    def on_data(self, ten_env: TenEnvTester, data) -> None:
        name = data.get_name()
        self.events.append(name)
        if name == "tts_audio_end":
            payload, _ = data.get_property_to_json("")
            self.audio_end_reason = json.loads(payload).get("reason")
            ten_env.stop_test()

    def on_audio_frame(self, ten_env: TenEnvTester, audio_frame):
        buf = audio_frame.lock_buf()
        try:
            self.audio_bytes += len(bytes(buf))
        finally:
            audio_frame.unlock_buf(buf)
        self.sample_rate = audio_frame.get_sample_rate()


@patch("yoob_tts_python.extension.YoobTTSClient")
def test_extension_sends_audio_start_frames_and_end(MockClient):
    instance = MockClient.return_value
    instance.clean = AsyncMock()
    instance.cancel = AsyncMock()
    instance.get_extra_metadata.return_value = {"voice": "w1243"}

    async def fake_get(text: str, request_id: str | None = None):
        yield b"\x01\x00" * 4800, Event.RESPONSE
        await asyncio.sleep(0.01)
        yield b"\x02\x00" * 4800, Event.RESPONSE
        yield None, Event.END

    instance.get.side_effect = fake_get

    tester = ExtensionTesterBasic()
    tester.set_test_mode_single(
        "yoob_tts_python",
        json.dumps({"params": {"api_key": "yoob-test-key", "voice": "w1243"}}),
    )
    tester.run()

    assert "tts_audio_start" in tester.events
    assert tester.events.index("tts_audio_start") < tester.events.index(
        "tts_audio_end"
    )
    assert tester.audio_bytes == 2 * 4800 * 2
    assert tester.sample_rate == 48000
    assert tester.audio_end_reason == 1


class ExtensionTesterError(ExtensionTester):
    def __init__(self):
        super().__init__()
        self.error = None

    def on_start(self, ten_env_tester: TenEnvTester) -> None:
        ten_env_tester.on_start_done()

    def on_data(self, ten_env: TenEnvTester, data) -> None:
        if data.get_name() == "error":
            payload, _ = data.get_property_to_json(None)
            self.error = json.loads(payload)
            ten_env.stop_test()


def test_missing_key_is_a_fatal_error():
    tester = ExtensionTesterError()
    tester.set_test_mode_single(
        "yoob_tts_python", json.dumps({"params": {"api_key": "", "voice": ""}})
    )
    tester.run()
    assert tester.error is not None
    assert tester.error["code"] == -1000
