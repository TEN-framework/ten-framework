import asyncio
from unittest.mock import AsyncMock, MagicMock

from ..config import Params
from ..extension import TencentASRExtension

from asr_standalone_test_env import configure_mock_ten_env_for_asr_on_init


def test_mute_finalize_reports_injected_silence_duration() -> None:
    async def run() -> None:
        extension = TencentASRExtension("test_tencent")
        extension.ten_env = MagicMock()
        configure_mock_ten_env_for_asr_on_init(extension.ten_env)
        extension.client = MagicMock()
        extension.client.send_pcm_data = AsyncMock()
        extension.config = MagicMock()
        extension.config.params.FinalizeMode = Params.FinalizeMode
        extension.config.params.finalize_mode = Params.FinalizeMode.MUTE_PKG
        extension.config.params.mute_pkg_duration_ms = 800
        extension.request_params = MagicMock(input_sample_rate=16000)
        extension.audio_timeline = MagicMock()
        extension.is_connected = MagicMock(return_value=True)
        extension.set_finalize_silence_duration_ms = MagicMock()

        await extension.finalize(None)

        extension.set_finalize_silence_duration_ms.assert_called_once_with(800)
        extension.client.send_pcm_data.assert_awaited_once_with(b"\x00" * 25600)
        extension.audio_timeline.add_silence_audio.assert_called_once_with(800)

    asyncio.run(run())
