import json
from types import SimpleNamespace

import aiohttp
import pytest

from yating_asr_python.client import (
    YatingASRClient,
    YatingClientError,
    YatingConnectionClosed,
)
from yating_asr_python.config import YatingASRConfig
from yating_asr_python.const import PIPELINE_LANGUAGES


class FakeResponse:
    def __init__(self, status, payload):
        self.status = status
        self.payload = payload

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        return None

    async def json(self, **_kwargs):
        return self.payload


class FakeWebSocket:
    def __init__(self, ready=None):
        self.ready = ready or {"status": "ok"}
        self.closed = False
        self.close_code = None
        self.sent = []

    async def receive(self):
        event, self.ready = self.ready, None
        return SimpleNamespace(
            type=aiohttp.WSMsgType.TEXT,
            data=json.dumps(event),
        )

    async def send_bytes(self, payload):
        self.sent.append(payload)

    async def close(self):
        self.closed = True


class FakeSession:
    def __init__(self, tokens, ready=None, status=201):
        self.tokens = list(tokens)
        self.ready = ready
        self.status = status
        self.closed = False
        self.posts = []
        self.websockets = []

    def post(self, url, **kwargs):
        self.posts.append((url, kwargs))
        token = self.tokens.pop(0) if self.tokens else ""
        return FakeResponse(
            self.status, {"success": self.status == 201, "auth_token": token}
        )

    async def ws_connect(self, url, **kwargs):
        websocket = FakeWebSocket(self.ready)
        self.websockets.append((url, kwargs, websocket))
        return websocket

    async def close(self):
        self.closed = True


def config():
    value = YatingASRConfig(
        api_key="offline-test-key",
        pipeline="asr-zh-tw-std",
        language="zh-TW",
    )
    value.update_params()
    return value


@pytest.mark.asyncio
async def test_token_request_and_ready_handshake_use_injected_transport_only():
    session = FakeSession(["one-time-1"])
    client = YatingASRClient(config(), session=session)
    await client.connect()
    assert client.is_ready
    assert session.posts[0][1]["headers"]["key"] == "offline-test-key"
    assert session.posts[0][1]["json"] == {"pipeline": "asr-zh-tw-std"}
    assert session.websockets[0][1]["params"] == {"token": "one-time-1"}


def test_custom_model_is_nested_under_token_options():
    value = config()
    value.s3_cus_model_key = "custom-model"
    assert value.token_request() == {
        "pipeline": "asr-zh-tw-std",
        "options": {"s3CusModelKey": "custom-model"},
    }


def test_default_parameters_target_taiwanese_and_match_official_contract():
    value = YatingASRConfig(params={"api_key": "offline-test-key"})
    value.update_params()

    assert value.pipeline == "asr-zh-tw-std"
    assert value.language == "zh-TW"
    assert value.chunk_size_bytes == 2000
    assert value.token_request() == {"pipeline": "asr-zh-tw-std"}
    assert value.max_reconnect_attempts == 0
    assert value.finalize_timeout_ms == 15_000


@pytest.mark.parametrize(("pipeline", "language"), PIPELINE_LANGUAGES.items())
def test_all_declared_pipeline_language_pairs(pipeline, language):
    value = YatingASRConfig(
        params={
            "api_key": "offline-test-key",
            "pipeline": pipeline,
            "language": language,
        }
    )

    value.update_params()

    assert value.pipeline == pipeline
    assert value.language == language
    assert value.token_request() == {"pipeline": pipeline}


@pytest.mark.asyncio
async def test_status_error_is_fatal_and_token_response_errors_are_classified():
    rejected = YatingASRClient(
        config(),
        session=FakeSession(
            ["one-time-1"],
            ready={"status": "error", "detail": "bad pipeline"},
        ),
    )
    with pytest.raises(YatingClientError) as caught:
        await rejected.connect()
    assert caught.value.code == "pipeline_error"
    assert not caught.value.retryable

    unavailable = YatingASRClient(config(), session=FakeSession([], status=503))
    with pytest.raises(YatingClientError) as caught:
        await unavailable.connect()
    assert caught.value.code == "503"
    assert caught.value.retryable


@pytest.mark.asyncio
async def test_offline_mode_blocks_uninjected_network_transport(monkeypatch):
    monkeypatch.setenv("YATING_ASR_TEST_MODE", "offline")
    client = YatingASRClient(config())
    with pytest.raises(YatingClientError) as caught:
        await client.connect()
    assert caught.value.code == "offline_test_network_blocked"
    assert not caught.value.retryable


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("close_code", "normal"),
    [(None, False), (1000, True), (1001, True)],
)
async def test_websocket_close_requires_an_explicit_normal_code(
    close_code, normal
):
    class ClosingWebSocket:
        closed = False

        def __init__(self):
            self.close_code = close_code

        async def receive(self):
            return SimpleNamespace(type=aiohttp.WSMsgType.CLOSED)

    client = YatingASRClient(config(), session=FakeSession([]))
    client._ws = ClosingWebSocket()

    with pytest.raises(YatingConnectionClosed) as caught:
        await client.receive_event()

    assert caught.value.normal is normal
    assert caught.value.close_code == close_code
