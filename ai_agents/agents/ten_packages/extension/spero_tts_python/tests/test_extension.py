"""Extension adapter tests for Spero TTS."""

from __future__ import annotations

import asyncio
import json
from unittest.mock import MagicMock

from spero_tts_python.extension import SperoTTSExtension
from spero_tts_python.spero_tts import SperoTTSClient


def _make_extension() -> SperoTTSExtension:
    return SperoTTSExtension("spero_tts_python")


def _config_json(**params) -> str:
    return json.dumps(
        {
            "dump": False,
            "params": {
                "api_key": "spero-test-key",
                "voice": "spero-f1",
                **params,
            },
        }
    )


def test_vendor_and_default_sample_rate():
    ext = _make_extension()
    assert ext.vendor() == "spero"
    assert ext.synthesize_audio_sample_rate() == 24000
    assert ext.vendor_metadata() == {}


def test_create_config_and_sample_rate():
    ext = _make_extension()
    config = asyncio.run(
        ext.create_config(
            _config_json(stream=False, sample_rate=16000, voice="spero-m1")
        )
    )
    ext.config = config  # type: ignore[assignment]
    assert ext.synthesize_audio_sample_rate() == 16000
    assert ext.vendor_metadata() == {
        "url": "https://api.spero.audio/v1/audio/speech",
        "model": "spero-v1",
        "voice": "spero-m1",
    }


def test_create_client_returns_spero_client():
    ext = _make_extension()
    config = asyncio.run(ext.create_config(_config_json()))
    client = asyncio.run(ext.create_client(config, MagicMock()))
    try:
        assert isinstance(client, SperoTTSClient)
        assert client.config is config
        assert client.get_extra_metadata() == {
            "model": "spero-v1",
            "voice": "spero-f1",
        }
    finally:
        asyncio.run(client.clean())
