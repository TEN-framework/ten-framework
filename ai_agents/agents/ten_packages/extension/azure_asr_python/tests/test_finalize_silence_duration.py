import asyncio
from unittest.mock import MagicMock

from ..extension import AzureASRExtension

from asr_standalone_test_env import configure_mock_ten_env_for_asr_on_init


def test_mute_finalize_reports_injected_silence_duration() -> None:
    async def run() -> None:
        extension = AzureASRExtension("test_microsoft")
        extension.ten_env = MagicMock()
        configure_mock_ten_env_for_asr_on_init(extension.ten_env)
        extension.config = MagicMock(
            mute_pkg_duration_ms=800, sample_rate=16000
        )
        extension.stream = MagicMock()
        extension.audio_timeline = MagicMock()
        extension.set_finalize_silence_duration_ms = MagicMock()

        await extension._handle_finalize_mute_pkg()

        extension.set_finalize_silence_duration_ms.assert_called_once_with(800)
        extension.stream.write.assert_called_once_with(b"\x00" * 25600)
        extension.audio_timeline.add_silence_audio.assert_called_once_with(800)

    asyncio.run(run())
