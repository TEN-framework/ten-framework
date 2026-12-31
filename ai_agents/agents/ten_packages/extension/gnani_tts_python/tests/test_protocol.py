import base64
import json

import pytest

from gnani_tts_python.config import GnaniTTSConfig
from gnani_tts_python.gnani_tts import GnaniTTSClient, GnaniTTSError


class FakeWebSocket:
    def __init__(self):
        self.sent = []
        self.incoming = [
            json.dumps({"type": "start", "request_id": "tts-1"}),
            json.dumps(
                {
                    "type": "audio",
                    "data": {
                        "chunk_index": 1,
                        "audio": base64.b64encode(b"\x01\x00\x02\x00").decode(),
                    },
                }
            ),
            json.dumps(
                {"type": "complete", "data": {"is_final": True, "audio": ""}}
            ),
        ]

    async def send(self, data):
        self.sent.append(data)

    async def recv(self):
        return self.incoming.pop(0)

    async def close(self):
        return None


@pytest.mark.anyio
async def test_stream_decodes_audio_and_waits_for_complete(monkeypatch):
    fake = FakeWebSocket()

    async def connect(*_args, **_kwargs):
        return fake

    monkeypatch.setattr(
        "gnani_tts_python.gnani_tts.websockets.connect", connect
    )
    client = GnaniTTSClient(GnaniTTSConfig(api_key="key"))
    events = [event async for event in client.synthesize("hello")]
    assert events[0]["type"] == "start"
    assert events[1]["audio"] == b"\x01\x00\x02\x00"
    request = json.loads(fake.sent[0])
    assert request["audio_config"]["container"] == "raw"
    assert request["audio_config"]["encoding"] == "pcm_s16le"


@pytest.mark.anyio
async def test_text_limit_is_reported_before_connect():
    client = GnaniTTSClient(GnaniTTSConfig(api_key="key"))
    with pytest.raises(GnaniTTSError, match="2,048"):
        async for _ in client.synthesize("x" * 2049):
            pass
