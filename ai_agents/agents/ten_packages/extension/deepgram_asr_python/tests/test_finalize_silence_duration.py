import asyncio
from unittest.mock import AsyncMock, MagicMock

from ..extension import DeepgramASRExtension

from asr_standalone_test_env import configure_mock_ten_env_for_asr_on_init


def test_mute_finalize_reports_injected_silence_duration() -> None:
    async def run() -> None:
        extension = DeepgramASRExtension("test_deepgram")
        extension.ten_env = MagicMock()
        configure_mock_ten_env_for_asr_on_init(extension.ten_env)
        extension.config = MagicMock(
            mute_pkg_duration_ms=1000, params={"sample_rate": 16000}
        )
        extension.recognition = MagicMock()
        extension.recognition.send_audio_frame = AsyncMock()
        extension.audio_timeline = MagicMock()
        extension.set_finalize_silence_duration_ms = MagicMock()

        await extension._handle_finalize_mute_pkg()

        extension.set_finalize_silence_duration_ms.assert_called_once_with(1000)
        extension.recognition.send_audio_frame.assert_awaited_once_with(
            b"\x00" * 32000
        )
        extension.audio_timeline.add_silence_audio.assert_called_once_with(1000)

    asyncio.run(run())
