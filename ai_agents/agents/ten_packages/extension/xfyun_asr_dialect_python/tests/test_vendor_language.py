import pytest

from ten_packages.extension.xfyun_asr_dialect_python.config import (
    XfyunDialectASRConfig,
)

_EN_VENDOR_MESSAGE = {
    "data": {
        "cn": {
            "st": {
                "type": "1",
                "rt": [
                    {
                        "ws": [
                            {
                                "cw": [
                                    {
                                        "w": " Traveler",
                                        "lg": "en",
                                    }
                                ]
                            }
                        ]
                    }
                ],
            }
        }
    },
    "msg_type": "result",
    "res_type": "asr",
}


def test_vendor_lg_maps_to_bcp47():
    assert (
        XfyunDialectASRConfig.asr_result_language_from_vendor(
            _EN_VENDOR_MESSAGE
        )
        == "en-US"
    )


def test_auto_detect_uses_vendor_language():
    config = XfyunDialectASRConfig(
        lang="autominor_pgs",
        recognized_language="",
        language="en-US",
    )
    assert config.result_language_for_message(_EN_VENDOR_MESSAGE) == "en-US"


def test_bcp47_maps_to_vendor_lg():
    assert XfyunDialectASRConfig.vendor_lg_from_bcp47("zh-TW") == "cn"
    assert XfyunDialectASRConfig.vendor_lg_from_bcp47("en-GB") == "en"
    assert XfyunDialectASRConfig.vendor_lg_from_bcp47("fil-PH") == "tl"


def test_fixed_language_ignores_vendor_tags():
    config = XfyunDialectASRConfig(
        lang="autodialect",
        language="zh-CN",
    )
    assert config.result_language_for_message(_EN_VENDOR_MESSAGE) == "zh-CN"


@pytest.mark.parametrize(
    "lg,expected",
    [
        ("cn", "zh-CN"),
        ("zh", "zh-CN"),
        ("ja", "ja-JP"),
        ("en", "en-US"),
        ("zz", "zz"),
    ],
)
def test_map_language_to_bcp47(lg, expected):
    assert XfyunDialectASRConfig._map_language_to_bcp47(lg) == expected