#
# This file is part of TEN Framework, an open source project.
# Licensed under the Apache License, Version 2.0.
# See the LICENSE file for more information.
#
import asyncio
import json
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from typing_extensions import override
from ten_runtime import (
    AsyncExtensionTester,
    AsyncTenEnvTester,
    Data,
    TenError,
    TenErrorCode,
)

from .. import extension as aliyun_extension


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


def test_arrearage_is_fatal_without_reconnect():
    """Arrearage means the account is overdue; reconnecting cannot fix it."""

    def create_recognition(*_args, callback, **_kwargs):
        recognition = MagicMock()

        def start():
            callback.on_open()
            callback.on_error(
                SimpleNamespace(
                    status_code=400,
                    code="Arrearage",
                    message="Access denied, account is not in good standing.",
                )
            )
            callback.on_close()

        recognition.start.side_effect = start
        return recognition

    with patch.object(
        aliyun_extension, "Recognition", side_effect=create_recognition
    ) as recognition_class:
        tester = FatalVendorErrorTester()
        tester.set_test_mode_single(
            "aliyun_asr_bigmodel_python",
            json.dumps({"params": {"api_key": "fake_api_key"}}),
        )
        err = tester.run()
        assert (
            err is None
        ), f"test_arrearage_is_fatal_without_reconnect err: {err}"
        assert len(tester.errors) == 1
        assert tester.errors[0]["code"] == -1000
        assert recognition_class.call_count == 1
