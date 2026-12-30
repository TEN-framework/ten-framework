from unittest.mock import AsyncMock, MagicMock

import pytest

from ..extension import SonioxASRExtension


@pytest.mark.asyncio
async def test_default_finalize_without_silence_reports_zero():
    extension = SonioxASRExtension("test_soniox")
    extension.ten_env = MagicMock()
    extension.config = MagicMock(
        default_finalize_send_silence=False,
        default_finalize_silence_duration_ms=800,
        dump_rotate_on_finalize=False,
    )
    extension.websocket = MagicMock()
    extension.websocket.finalize = AsyncMock()
    extension._send_silence_packets = AsyncMock()
    extension.set_finalize_silence_duration_ms = MagicMock()

    await extension._real_finalize()

    extension.set_finalize_silence_duration_ms.assert_called_once_with(0)
    extension._send_silence_packets.assert_not_awaited()
    extension.websocket.finalize.assert_awaited_once_with(
        0, before_send_callback=None
    )


@pytest.mark.asyncio
async def test_default_finalize_reports_only_sent_pcm_silence():
    extension = SonioxASRExtension("test_soniox")
    extension.ten_env = MagicMock()
    extension.config = MagicMock(
        default_finalize_send_silence=True,
        default_finalize_silence_duration_ms=800,
        dump_rotate_on_finalize=False,
    )
    extension.websocket = MagicMock()
    extension.websocket.finalize = AsyncMock()
    extension._send_silence_packets = AsyncMock()
    extension.set_finalize_silence_duration_ms = MagicMock()

    await extension._real_finalize(300)

    extension.set_finalize_silence_duration_ms.assert_called_once_with(800)
    extension._send_silence_packets.assert_awaited_once_with(800)
    extension.websocket.finalize.assert_awaited_once_with(
        1100, before_send_callback=None
    )
