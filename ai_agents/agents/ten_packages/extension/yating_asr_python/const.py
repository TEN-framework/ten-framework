"""Constants shared by the Yating ASR extension."""

VENDOR = "yating"

DEFAULT_TOKEN_URL = "https://asr.api.yating.tw/v1/token"
DEFAULT_WEBSOCKET_URL = "wss://asr.api.yating.tw/ws/v1/"
DEFAULT_PIPELINE = "asr-zh-tw-std"
OFFICIAL_CHUNK_SIZE_BYTES = 2000

PIPELINE_LANGUAGES = {
    "asr-zh-en-std": "zh-CN",
    "asr-zh-tw-std": "zh-TW",
    "asr-en-std": "en-US",
    "asr-jp-std": "ja-JP",
}

FINALIZE_MODE = "empty_frame_then_reconnect"
SAMPLE_RATE = 16_000
CHANNELS = 1
SAMPLE_WIDTH = 2
