from ..config import FishAudioASRConfig


def test_asr_result_language_uses_vendor_code_when_no_default():
    config = FishAudioASRConfig(api_key="secret")
    assert config.asr_result_language("en") == "en-US"
    assert config.asr_result_language(None) == ""


def test_asr_result_language_default_overrides_vendor_mapping():
    config = FishAudioASRConfig(
        api_key="secret",
        result_language_default="zh-CN",
    )
    assert config.asr_result_language("en") == "zh-CN"


def test_result_language_default_from_params_update():
    config = FishAudioASRConfig(
        api_key="secret",
        params={"result_language_default": "  ja-JP  "},
    )
    config.update(config.params)
    assert config.asr_result_language("en") == "ja-JP"
