from unittest.mock import AsyncMock, MagicMock

import pytest
from ten_ai_base.message import ModuleErrorCode

from ..extension import BytedanceASRLLMExtension


@pytest.fixture
def extension():
    ext = BytedanceASRLLMExtension("test_extension")
    env = AsyncMock()
    env.log = MagicMock()
    env.log_debug = MagicMock()
    env.log_info = MagicMock()
    env.log_warn = MagicMock()
    env.log_error = MagicMock()
    ext.ten_env = env
    ext.client = MagicMock()
    ext.send_asr_error = AsyncMock()
    ext._reconnect_once = AsyncMock()
    return ext


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [401, 403])
async def test_rejected_handshake_is_fatal_without_reconnect(extension, status):
    """401 is an invalid key; 403 is a resource the account was not granted."""
    await extension._on_asr_error(
        status, f"server rejected WebSocket connection: HTTP {status}"
    )

    error = extension.send_asr_error.await_args.args[0]
    assert error.code == int(ModuleErrorCode.FATAL_ERROR.value)
    extension._reconnect_once.assert_not_awaited()

    # A later transport error must not restart the connection either.
    await extension._on_asr_error(1006, "connection closed")
    extension._reconnect_once.assert_not_awaited()


@pytest.mark.asyncio
async def test_server_busy_handshake_reconnects(extension):
    await extension._on_asr_error(
        503, "server rejected WebSocket connection: HTTP 503"
    )

    error = extension.send_asr_error.await_args.args[0]
    assert error.code == int(ModuleErrorCode.NON_FATAL_ERROR.value)
    extension._reconnect_once.assert_awaited_once()


@pytest.mark.asyncio
async def test_config_update_allows_reconnect_after_rejection(extension):
    """A config update may carry a new key, so it clears the fatal state."""
    extension.config = MagicMock()
    extension.config.params = {}
    extension._replace_connection = AsyncMock()
    await extension._on_asr_error(
        401, "server rejected WebSocket connection: HTTP 401"
    )

    ok, _ = await extension._run_update_configs({"params": {"api_key": "new"}})

    assert ok
    extension._replace_connection.assert_awaited_once()
    await extension._on_asr_error(1006, "connection closed")
    extension._reconnect_once.assert_awaited_once()
