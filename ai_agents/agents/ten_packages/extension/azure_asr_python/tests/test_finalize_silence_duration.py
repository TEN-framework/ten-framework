from unittest.mock import MagicMock

import pytest

from ..extension import AzureASRExtension


@pytest.mark.asyncio
async def test_mute_finalize_reports_injected_silence_duration():
    extension = AzureASRExtension("test_microsoft")
    extension.ten_env = MagicMock()
    extension.config = MagicMock(mute_pkg_duration_ms=800, sample_rate=16000)
    extension.stream = MagicMock()
    extension.audio_timeline = MagicMock()
    extension.set_finalize_silence_duration_ms = MagicMock()

    await extension._handle_finalize_mute_pkg()

    extension.set_finalize_silence_duration_ms.assert_called_once_with(800)
    extension.stream.write.assert_called_once_with(b"\x00" * 25600)
    extension.audio_timeline.add_silence_audio.assert_called_once_with(800)
