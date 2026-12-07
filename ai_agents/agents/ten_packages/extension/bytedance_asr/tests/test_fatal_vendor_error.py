#
# This file is part of TEN Framework, an open source project.
# Licensed under the Apache License, Version 2.0.
# See the LICENSE file for more information.
#
import asyncio
import json
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from ten_runtime import (
    AsyncExtensionTester,
    AsyncTenEnvTester,
    AudioFrame,
    Data,
    TenError,
    TenErrorCode,
)


class FatalVendorErrorTester(AsyncExtensionTester):
    def __init__(self):
        super().__init__()
        self.stopped = False
        self.errors: list[dict] = []
        self.sender_task: asyncio.Task[None] | None = None
        self.timeout_task: asyncio.Task[None] | None = None

    async def audio_sender(self, ten_env: AsyncTenEnvTester):
        # Keep sending audio: a fatal error must not reconnect from send_audio.
        while not self.stopped:
            chunk = b"\x01\x02" * 160
            audio_frame = AudioFrame.create("pcm_frame")
            audio_frame.set_property_from_json(
                "metadata", json.dumps({"session_id": "123"})
            )
            audio_frame.alloc_buf(len(chunk))
            buf = audio_frame.lock_buf()
            buf[:] = chunk
            audio_frame.unlock_buf(buf)
            await ten_env.send_audio_frame(audio_frame)
            await asyncio.sleep(0.1)

    async def _fail_on_timeout(self, ten_env: AsyncTenEnvTester) -> None:
        await asyncio.sleep(5.0)
        ten_env.stop_test(
            TenError.create(TenErrorCode.ErrorCodeGeneric, "no error received")
        )

    async def _stop_after_reconnect_window(
        self, ten_env: AsyncTenEnvTester
    ) -> None:
        # Longer than the first reconnect backoff (0.3s) and several frames.
        await asyncio.sleep(1.0)
        if self.timeout_task:
            self.timeout_task.cancel()
        ten_env.stop_test()

    async def on_start(self, ten_env: AsyncTenEnvTester) -> None:
        self.sender_task = asyncio.create_task(self.audio_sender(ten_env))
        self.timeout_task = asyncio.create_task(self._fail_on_timeout(ten_env))

    async def on_data(self, ten_env: AsyncTenEnvTester, data: Data) -> None:
        if data.get_name() != "error":
            return
        self.errors.append(json.loads(data.get_property_to_json(None)[0]))
        if len(self.errors) == 1:
            asyncio.create_task(self._stop_after_reconnect_window(ten_env))

    async def on_stop(self, ten_env: AsyncTenEnvTester) -> None:
        self.stopped = True
        if self.sender_task:
            self.sender_task.cancel()
            try:
                await self.sender_task
            except asyncio.CancelledError:
                pass


@pytest.mark.parametrize(
    "error_code",
    [
        1001,  # invalid request params
        1002,  # access denied
    ],
)
def test_fatal_vendor_error_without_reconnect(error_code):
    """Retrying with the same config and token cannot fix these errors."""

    def create_client(*_args, on_error, **_kwargs):
        client = MagicMock()

        async def start():
            asyncio.get_event_loop().create_task(
                on_error(error_code, "vendor rejected the request")
            )

        client.start.side_effect = start
        client.send = AsyncMock()
        client.finish = AsyncMock()
        client.websocket.state.name = "OPEN"
        return client

    # Patch the module the TEN runtime loads, as the existing mock does.
    with patch(
        "ten_packages.extension.bytedance_asr.extension.AsrWsClient",
        side_effect=create_client,
    ) as client_class:
        tester = FatalVendorErrorTester()
        tester.set_test_mode_single(
            "bytedance_asr",
            json.dumps(
                {
                    "appid": "dummy_app_id",
                    "token": "dummy_token",
                    "language": "en-US",
                }
            ),
        )
        err = tester.run()
        assert err is None, f"test_fatal_vendor_error err: {err}"
        assert len(tester.errors) == 1
        assert tester.errors[0]["code"] == -1000
        assert client_class.call_count == 1
