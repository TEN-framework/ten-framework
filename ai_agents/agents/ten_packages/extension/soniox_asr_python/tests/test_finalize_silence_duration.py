import asyncio
from unittest.mock import AsyncMock, MagicMock

from ..extension import SonioxASRExtension

from asr_standalone_test_env import configure_mock_ten_env_for_asr_on_init


def test_default_finalize_without_silence_reports_zero() -> None:
    async def run() -> None:
        extension = SonioxASRExtension("test_soniox")
        extension.ten_env = MagicMock()
        configure_mock_ten_env_for_asr_on_init(extension.ten_env)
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

    asyncio.run(run())


def test_default_finalize_reports_only_sent_pcm_silence() -> None:
    async def run() -> None:
        extension = SonioxASRExtension("test_soniox")
        extension.ten_env = MagicMock()
        configure_mock_ten_env_for_asr_on_init(extension.ten_env)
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

    asyncio.run(run())
