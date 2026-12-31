import json
from unittest.mock import AsyncMock

import pytest
from websockets.exceptions import ConnectionClosedError

from murf_asr_python.config import MurfASRConfig
from murf_asr_python.murf_asr import MurfASRClient, MurfASRError


class FakeWebSocket:
    def __init__(self):
        self.sent = []
        self.incoming = [
            json.dumps(
                {
                    "type": "SessionStarted",
                    "request_id": "session-1",
                }
            ),
            json.dumps(
                {
                    "type": "partial",
                    "transcript": "hello",
                    "rawEvent": {"event": "Update"},
                }
            ),
        ]

    async def send(self, data):
        self.sent.append(data)

    async def recv(self):
        return self.incoming.pop(0)

    async def close(self):
        return None


@pytest.mark.anyio
async def test_session_audio_config_and_partial(monkeypatch):
    fake = FakeWebSocket()

    async def connect(*_args, **_kwargs):
        return fake

    monkeypatch.setattr("murf_asr_python.murf_asr.websockets.connect", connect)
    client = MurfASRClient(MurfASRConfig(api_key="key"))
    await client.connect()
    await client.send_audio(b"\0" * 640)
    result = await client.recv()
    assert client.request_id == "session-1"
    assert result["type"] == "partial"
    assert json.loads(fake.sent[0])["type"] == "AudioConfig"
    assert fake.sent[1] == b"\0" * 640


@pytest.mark.anyio
@pytest.mark.parametrize("send_audio", [True, False], ids=["audio", "control"])
@pytest.mark.parametrize(
    "failure",
    [ConnectionClosedError(None, None), ConnectionResetError("reset")],
    ids=["closed", "reset"],
)
async def test_send_failure_raises_asr_error(send_audio, failure):
    client = MurfASRClient(MurfASRConfig(api_key="key"))
    client.ws = AsyncMock()
    client.ws.send.side_effect = failure

    with pytest.raises(MurfASRError) as exc:
        if send_audio:
            await client.send_audio(b"\0" * 640)
        else:
            await client.send_control({"type": "Finalize"})

    assert exc.value.__cause__ is failure
