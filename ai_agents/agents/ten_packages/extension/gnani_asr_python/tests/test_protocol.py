import json

import pytest

from gnani_asr_python.config import GnaniASRConfig
from gnani_asr_python.gnani_asr import GnaniASRClient


class FakeWebSocket:
    def __init__(self):
        self.sent = []
        self.incoming = [
            json.dumps(
                {
                    "type": "connected",
                    "request_id": "request-1",
                }
            ),
            json.dumps({"type": "transcript", "text": "hello"}),
        ]

    async def send(self, data):
        self.sent.append(data)

    async def recv(self):
        return self.incoming.pop(0)

    async def close(self):
        return None


@pytest.mark.anyio
async def test_connect_and_commit(monkeypatch):
    fake = FakeWebSocket()

    async def connect(*_args, **_kwargs):
        return fake

    monkeypatch.setattr(
        "gnani_asr_python.gnani_asr.websockets.connect", connect
    )
    config = GnaniASRConfig(api_key="key")
    client = GnaniASRClient(config)
    await client.connect()
    await client.send_audio(b"\0" * 1024)
    await client.send_control({"type": "commit"})
    result = await client.recv()
    assert client.request_id == "request-1"
    assert result["type"] == "transcript"
    assert fake.sent[0] == b"\0" * 1024
    assert json.loads(fake.sent[1]) == {"type": "commit"}
