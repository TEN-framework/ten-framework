import json

import pytest

from murf_asr_python.config import MurfASRConfig
from murf_asr_python.murf_asr import MurfASRClient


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
