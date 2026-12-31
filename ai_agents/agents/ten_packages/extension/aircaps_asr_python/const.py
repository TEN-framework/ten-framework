MODULE_NAME_ASR = "asr"
VENDOR = "aircaps"
DUMP_FILE_NAME = "aircaps_asr_in.pcm"

# Asked once before every session for the lowest-latency server that can take
# one now; the answer is never cached across sessions.
DEFAULT_LOOKUP_URL = "https://api.aircaps.com/v1/realtime/endpoint"
# Used only when the lookup keeps failing and no address was ever looked up.
FALLBACK_URL = "wss://api.aircaps.com/v1/realtime"
LOOKUP_ATTEMPTS = 3
LOOKUP_TIMEOUT_S = 5.0

DEFAULT_MODEL = "aircaps-live-1"
MODELS = ("aircaps-live-1",)
# Identifies this WebSocket client to the vendor (the `client` start field).
CLIENT = "ten-framework"

# Input audio: 16 kHz mono PCM16, sent in 20 ms frames as the vendor asks.
SAMPLE_RATE = 16000
BYTES_PER_MS = SAMPLE_RATE * 2 // 1000
BATCH_BYTES = 20 * BYTES_PER_MS
# The writer holds at most 1 s of audio; send_audio waits for room.
WRITER_CAPACITY_BYTES = 1000 * BYTES_PER_MS
WRITE_DEADLINE_S = 2.0
# Vendor messages waiting for the extension; more is a connection error.
DISPATCH_CAPACITY = 256
CONNECT_TIMEOUT_S = 10.0
# `ready` follows `start` after the server has loaded the model.
READY_TIMEOUT_S = 15.0
CLOSE_TIMEOUT_S = 1.0
# The vendor ends a session after 45 s without audio or ping.
KEEPALIVE_S = 15.0

# Base-class buffer kept while disconnected. The vendor ends a session that
# receives more than 2 s of audio faster than real time, and this buffer is sent
# in one burst after a reconnect, so it holds less than that; older audio is
# dropped first.
AUDIO_BUFFER_BYTE_LIMIT = 1500 * BYTES_PER_MS

DEFAULT_FINALIZE_TIMEOUT_MS = 1000
# 0 retries for ever; a positive limit ends in a fatal error.
DEFAULT_RECONNECT_MAX_ATTEMPTS = 0
DEFAULT_RECONNECT_DELAY_MS = 500
RECONNECT_MAX_DELAY_S = 4.0
# Three sessions in a row that close this soon after opening are fatal.
FAST_CLOSE_S = 1.0
FAST_CLOSE_LIMIT = 3

# HTTP statuses on the lookup or the upgrade that can never succeed on retry.
FATAL_HTTP_STATUSES = frozenset({400, 401, 402, 403, 404})
# Vendor error codes that the same request meets again on every retry.
FATAL_VENDOR_CODES = frozenset(
    {
        "unauthorized",
        "account_disabled",
        "unsupported_model",
        "invalid_start",
        "invalid_message",
        "insufficient_balance",
        "audio_before_ready",
        "invalid_audio_frame",
    }
)

MAX_KEYTERMS = 60
MAX_KEYTERM_LENGTH = 100

# Start fields this extension sets itself; a caller value is dropped.
PINNED_START = {
    "model": DEFAULT_MODEL,
    "client": CLIENT,
    "encoding": "pcm_s16le",
    "sample_rate": SAMPLE_RATE,
    "channels": 1,
    "transcript_text": "incremental",
}
# Local keys, never sent to the vendor.
LOCAL_KEYS = frozenset({"api_key", "url", "lookup_url"})

LANGUAGES = frozenset(["en", "es", "fr", "de", "pt", "hi", "ja", "ko", "zh"])
# Vendor codes reported in results as BCP-47.
REPORTED_LANGUAGE = {
    "en": "en-US",
    "es": "es-ES",
    "fr": "fr-FR",
    "de": "de-DE",
    "pt": "pt-BR",
    "hi": "hi-IN",
    "ja": "ja-JP",
    "ko": "ko-KR",
    "zh": "zh-CN",
}

# End-of-turn settings, checked against the documented ranges.
END_OF_TURN_MODES = ("min_latency", "balanced", "max_accuracy")
END_OF_TURN_RANGES = {
    "end_of_turn_threshold": (0.2, 0.9),
    "min_turn_silence_ms": (0, 1000),
    "vad_threshold": (0.3, 0.9),
}
