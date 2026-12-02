from cosy_tts_python.config import CosyTTSConfig
from cosy_tts_python.extension import CosyTTSExtension


def test_vendor_metadata_contains_provider_identity() -> None:
    extension = CosyTTSExtension("cosy")
    extension.config = CosyTTSConfig(
        api_key="cosy-secret-key",
        model="cosyvoice-v3-flash",
        voice="longanyang",
        url="wss://example.test/tts?token=query-secret",
    )

    metadata = extension.vendor_metadata()

    assert metadata["name"] == "cosy"
    assert metadata["url"] == "wss://example.test/tts?token=query-secret"
    assert metadata["api_key"] == "cosy-secret-key"
    assert metadata["model"] == "cosyvoice-v3-flash"
    assert metadata["voice"] == "longanyang"
