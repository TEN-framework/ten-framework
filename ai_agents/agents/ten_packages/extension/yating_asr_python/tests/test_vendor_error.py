from unittest.mock import MagicMock

import pytest

from ten_ai_base.message import ModuleErrorCode
from yating_asr_python.client import (
    YatingClientError,
    YatingConnectionClosed,
)

from .mock import make_extension


@pytest.mark.asyncio
async def test_auth_error_is_fatal_and_does_not_retry():
    extension, _ = make_extension()
    extension.client = None
    extension._schedule_reconnect = MagicMock()
    error = YatingClientError("401", "authentication failed", retryable=False)

    await extension._report_connection_failure(error)

    assert extension._permanent_error is error
    reported = extension.send_asr_error.await_args.args[0]
    assert reported.code == int(ModuleErrorCode.FATAL_ERROR.value)
    assert reported.vendor_info.vendor == "yating"
    assert reported.vendor_info.code == "401"
    extension._schedule_reconnect.assert_not_called()


@pytest.mark.asyncio
async def test_server_error_is_nonfatal_and_retries_without_secret_leak():
    extension, _ = make_extension()
    extension.client = None
    extension._schedule_reconnect = MagicMock()
    error = YatingClientError("503", "temporary failure", retryable=True)

    await extension._report_connection_failure(error)

    reported = extension.send_asr_error.await_args.args[0]
    assert reported.code == int(ModuleErrorCode.NON_FATAL_ERROR.value)
    assert "offline-test-key" not in reported.message
    extension._schedule_reconnect.assert_called_once()


@pytest.mark.asyncio
async def test_close_without_code_reports_recoverable_vendor_error():
    extension, _ = make_extension()
    extension._schedule_reconnect = MagicMock()

    await extension._lose_connection(
        YatingConnectionClosed(None, normal=False),
        extension._connection_epoch,
    )

    reported = extension.send_asr_error.await_args.args[0]
    assert reported.code == int(ModuleErrorCode.NON_FATAL_ERROR.value)
    assert reported.vendor_info.vendor == "yating"
    assert reported.vendor_info.code == "connection_closed"
    extension._schedule_reconnect.assert_called_once()
