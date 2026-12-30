import json
from unittest.mock import AsyncMock, MagicMock

from yating_asr_python.config import YatingASRConfig
from yating_asr_python.extension import YatingASRExtension

from asr_standalone_test_env import configure_mock_ten_env_for_asr_on_init


class FakeYatingClient:
    def __init__(self) -> None:
        self.is_ready = True
        self.sent: list[bytes] = []
        self.closed = False
        self.token_latency_ms = 2
        self.ready_latency_ms = 3

    async def send_bytes(self, payload: bytes) -> None:
        self.sent.append(payload)

    async def close(self) -> None:
        self.is_ready = False
        self.closed = True


def make_extension() -> tuple[YatingASRExtension, FakeYatingClient]:
    extension = YatingASRExtension("yating")
    config = YatingASRConfig(
        api_key="offline-test-key",
        pipeline="asr-zh-tw-std",
        language="zh-TW",
        reconnect_initial_delay_ms=1,
        reconnect_max_delay_ms=2,
        finalize_timeout_ms=100,
    )
    config.update_params()
    extension.config = config
    extension.ten_env = MagicMock()
    configure_mock_ten_env_for_asr_on_init(extension.ten_env)
    extension.auto_connect = False
    extension._connection_requested = False

    for name in (
        "send_asr_result",
        "send_asr_error",
        "send_asr_finalize_end",
        "send_connect_delay_metrics",
        "send_vendor_metrics",
        "on_connected",
        "on_disconnected",
    ):
        setattr(extension, name, AsyncMock())

    client = FakeYatingClient()
    extension.client = client
    return extension, client


def audio_frame(payload: bytes = bytes(320), session_id: str | None = None):
    frame = MagicMock()
    frame.get_buf.return_value = payload
    frame.lock_buf.return_value = payload
    metadata = ""
    if session_id is not None:
        metadata = json.dumps({"session_id": session_id})
    frame.get_property_to_json.return_value = (metadata, None)
    return frame
