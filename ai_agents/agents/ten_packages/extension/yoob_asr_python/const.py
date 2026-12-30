DUMP_FILE_NAME = "yoob_asr_in.pcm"
MODULE_NAME_ASR = "asr"

# Cap on the buffered-audio-frames byte size when the connection is down so a
# long outage cannot grow memory unbounded.
AUDIO_BUFFER_BYTE_LIMIT = 10 * 1024 * 1024  # 10 MB


# The streaming endpoint takes 16 kHz, 16-bit little-endian, mono PCM.
YOOB_SAMPLE_RATE = 16000

# Error codes the socket sends that a retry cannot fix.
FATAL_ERROR_CODES = {
    "invalid_api_key",
    "insufficient_credits",
    "allowance_exhausted",
    "key_expired",
    "key_scope",
    "unsupported_language",
    "model_not_found",
    "bad_config",
}
FATAL_HTTP_STATUS = {401, 402, 403}

# Peak (16-bit) above which sent audio counts as possible speech: about -50 dBFS.
AUDIBLE_PEAK = 100
