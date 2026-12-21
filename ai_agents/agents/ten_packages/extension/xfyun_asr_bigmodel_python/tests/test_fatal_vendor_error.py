#
# This file is part of TEN Framework, an open source project.
# Licensed under the Apache License, Version 2.0.
# See the LICENSE file for more information.
#
import asyncio
import json
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from typing_extensions import override
from ten_runtime import (
    AsyncExtensionTester,
    AsyncTenEnvTester,
    Data,
    TenError,
    TenErrorCode,
)

from .. import extension as xfyun_extension


class FatalVendorErrorTester(AsyncExtensionTester):
    def __init__(self):
        super().__init__()
        self.errors: list[dict] = []
        self.timeout_task: asyncio.Task[None] | None = None

    async def _fail_on_timeout(self, ten_env: AsyncTenEnvTester) -> None:
        await asyncio.sleep(5.0)
        ten_env.stop_test(
            TenError.create(TenErrorCode.ErrorCodeGeneric, "no error received")
        )

    async def _stop_after_reconnect_window(
        self, ten_env: AsyncTenEnvTester
    ) -> None:
        # Longer than the first reconnect backoff (0.3s).
        await asyncio.sleep(1.0)
        if self.timeout_task:
            self.timeout_task.cancel()
        ten_env.stop_test()

    @override
    async def on_start(self, ten_env_tester: AsyncTenEnvTester) -> None:
        self.timeout_task = asyncio.create_task(
            self._fail_on_timeout(ten_env_tester)
        )

    @override
    async def on_data(
        self, ten_env_tester: AsyncTenEnvTester, data: Data
    ) -> None:
        if data.get_name() != "error":
            return
        self.errors.append(json.loads(data.get_property_to_json()[0]))
        if len(self.errors) == 1:
            asyncio.create_task(
                self._stop_after_reconnect_window(ten_env_tester)
            )


@pytest.mark.parametrize(
    "error_code",
    [
        401,  # handshake rejected: invalid key or signature
        11200,  # usage over the limit or feature not authorized
    ],
)
def test_auth_or_quota_error_is_fatal_without_reconnect(error_code):
    def create_recognition(*_args, callback, **_kwargs):
        recognition = MagicMock()

        async def start():
            await callback.on_error("rejected", error_code)
            await callback.on_close()
            return False

        recognition.start = AsyncMock(side_effect=start)
        recognition.is_connected.return_value = False
        recognition.stop = AsyncMock()
        recognition.close = AsyncMock()
        recognition.stop_consumer = AsyncMock()
        recognition.send_audio_frame = AsyncMock()
        return recognition

    with patch.object(
        xfyun_extension,
        "XfyunWSRecognition",
        side_effect=create_recognition,
    ) as recognition_class:
        tester = FatalVendorErrorTester()
        tester.set_test_mode_single(
            "xfyun_asr_bigmodel_python",
            json.dumps(
                {
                    "params": {
                        "app_id": "fake_app_id",
                        "api_key": "fake_api_key",
                        "api_secret": "fake_api_secret",
                    }
                }
            ),
        )
        err = tester.run()
        assert err is None, f"test_auth_or_quota_error_is_fatal err: {err}"
        assert len(tester.errors) == 1
        assert tester.errors[0]["code"] == -1000
        assert tester.errors[0]["vendor_info"]["code"] == str(error_code)
        assert recognition_class.call_count == 1
