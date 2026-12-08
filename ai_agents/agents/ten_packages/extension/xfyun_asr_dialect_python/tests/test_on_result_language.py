import asyncio
from unittest.mock import AsyncMock, MagicMock

from ten_packages.extension.xfyun_asr_dialect_python.config import (
    XfyunDialectASRConfig,
)
from ten_packages.extension.xfyun_asr_dialect_python.extension import (
    XfyunDialectASRExtension,
)


def test_on_result_auto_detect_emits_vendor_bcp47_language():
    async def run():
        extension = XfyunDialectASRExtension("xfyun_asr_dialect_python")
        extension.ten_env = MagicMock()
        extension.config = XfyunDialectASRConfig(
            lang="autominor_pgs",
            recognized_language="",
        )
        extension.send_asr_result = AsyncMock()
        message = {
            "data": {
                "seg_id": 1,
                "cn": {
                    "st": {
                        "type": "0",
                        "bg": 0,
                        "ed": 1000,
                        "rt": [
                            {
                                "ws": [
                                    {
                                        "cw": [
                                            {"w": "你好", "lg": "cn"},
                                        ]
                                    }
                                ]
                            }
                        ],
                    }
                },
                "ls": True,
            }
        }
        await extension.on_result(message)
        result = extension.send_asr_result.await_args.args[0]
        assert result.text == "你好"
        assert result.final is True
        assert result.language == "zh-CN"

    asyncio.run(run())