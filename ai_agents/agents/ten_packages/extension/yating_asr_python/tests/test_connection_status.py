import asyncio
import json
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from .mock import FakeYatingClient, make_extension


class _ConnectableClient(FakeYatingClient):
    def __init__(self, _config):
        super().__init__()

    async def connect(self):
        return None

    async def receive_event(self):
        await asyncio.Future()


@pytest.mark.asyncio
async def test_connection_status_emits_connecting_connected_disconnected():
    extension, _ = make_extension()
    extension.client = None
    extension.ten_env.send_data = AsyncMock()
    del extension.on_connected
    del extension.on_disconnected
    extension._schedule_reconnect = MagicMock()

    with patch(
        "yating_asr_python.extension.YatingASRClient",
        _ConnectableClient,
    ):
        await extension.start_connection()

    epoch = extension._connection_epoch
    await extension._lose_connection(None, epoch)

    payloads = []
    for call in extension.ten_env.send_data.await_args_list:
        data = call.args[0]
        assert data.get_name() == "connection_status_changed"
        raw, error = data.get_property_to_json(None)
        assert error is None
        payloads.append(json.loads(raw))

    assert [payload["current"] for payload in payloads] == [
        "connecting",
        "connected",
        "disconnected",
    ]
    assert [payload["last"] for payload in payloads] == [
        "disconnected",
        "connecting",
        "connected",
    ]
    assert all(
        payload["vendor_info"]["vendor"] == "yating" for payload in payloads
    )
    extension._schedule_reconnect.assert_called_once()
