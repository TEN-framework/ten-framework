import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

from ..config import AzureASRConfig
from .. import extension as extension_module
from ..extension import AzureASRExtension


def test_params_model_merged_into_config():
    config = AzureASRConfig(key="k", region="eastus")
    config.update(
        {
            "model": "mai-transcribe-2-streaming",
        }
    )
    assert config.model == "mai-transcribe-2-streaming"


def test_vendor_metadata_includes_model():
    ext = AzureASRExtension("test")
    ext.config = AzureASRConfig.model_validate(
        {
            "key": "secret-key",
            "region": "eastus",
            "model": "mai-transcribe-2-streaming",
        }
    )

    assert ext.vendor_metadata() == {
        "key": "secret-key",
        "region": "eastus",
        "model": "mai-transcribe-2-streaming",
    }


def test_start_connection_sets_speech_config_model():
    async def run_test() -> None:
        extension = AzureASRExtension("test")
        extension.ten_env = MagicMock()
        extension.ten_env.log_info = MagicMock()
        extension.ten_env.log_debug = MagicMock()
        extension.config = AzureASRConfig(
            key="key",
            region="eastus",
            model="mai-transcribe-2-streaming",
        )
        extension.reconnect_manager = MagicMock()
        extension.ten_env.send_data = AsyncMock()
        extension._emit_connection_transition = AsyncMock()  # type: ignore[method-assign]
        extension._register_azure_event_handlers = AsyncMock()  # type: ignore[method-assign]
        extension.input_audio_channels = lambda: 1  # type: ignore[method-assign]
        extension.input_audio_sample_rate = lambda: 16000  # type: ignore[method-assign]
        extension.input_audio_sample_width = lambda: 2  # type: ignore[method-assign]

        speech_config_instance = MagicMock()

        with patch.object(
            extension_module.speechsdk,
            "SpeechConfig",
            return_value=speech_config_instance,
        ), patch.object(
            extension_module.speechsdk,
            "SpeechRecognizer",
            return_value=MagicMock(),
        ), patch.object(
            extension_module.speechsdk.audio,
            "PushAudioInputStream",
            return_value=MagicMock(),
        ), patch.object(
            extension_module.speechsdk.audio,
            "AudioConfig",
            return_value=MagicMock(),
        ), patch.object(
            extension_module.speechsdk.audio,
            "AudioStreamFormat",
            return_value=MagicMock(),
        ):
            await extension.start_connection()

        assert speech_config_instance.model == "mai-transcribe-2-streaming"

    asyncio.run(run_test())
