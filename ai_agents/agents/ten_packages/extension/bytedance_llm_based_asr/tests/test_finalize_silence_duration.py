import asyncio
from unittest.mock import AsyncMock, MagicMock

from ..extension import BytedanceASRLLMExtension

from asr_standalone_test_env import configure_mock_ten_env_for_asr_on_init


def test_finalize_reports_client_injected_silence_duration() -> None:
    async def run() -> None:
        extension = BytedanceASRLLMExtension("test_bytedance_bigmodel")
        extension.ten_env = MagicMock()
        configure_mock_ten_env_for_asr_on_init(extension.ten_env)
        extension.config = MagicMock()
        extension.config.get_mute_pkg_duration_ms.return_value = 800
        extension.client = MagicMock()
        extension.client.finalize = AsyncMock()
        extension.connected = True
        extension.audio_timeline = MagicMock()
        extension.set_finalize_silence_duration_ms = MagicMock()

        await extension.finalize(None)

        extension.set_finalize_silence_duration_ms.assert_called_once_with(800)
        extension.client.finalize.assert_awaited_once_with()
        extension.audio_timeline.add_silence_audio.assert_called_once_with(800)

    asyncio.run(run())
