MODULE_NAME_ASR = "asr"
VENDOR = "muse"
DUMP_FILE_NAME = "muse_asr_in.pcm"

DEFAULT_URL = "wss://api.meta.ai/v1/asr/realtime"
DEFAULT_MODEL = "muse-voice-transcribe-1.0"
MODELS = ("muse-voice-transcribe-1.0",)

# Input audio: 16 kHz mono PCM16, which the vendor resamples to its native
# 24 kHz. Sent in 40 ms frames, paced at real time by the audio source.
SAMPLE_RATE = 16000
AUDIO_ENCODING = "PCM_16KHZ"
BYTES_PER_MS = SAMPLE_RATE * 2 // 1000
BATCH_BYTES = 40 * BYTES_PER_MS
# The writer holds at most 1 s of audio; send_audio waits for room.
WRITER_CAPACITY_BYTES = 1000 * BYTES_PER_MS
WRITE_DEADLINE_S = 2.0
# Vendor messages waiting for the extension; more is a connection error.
DISPATCH_CAPACITY = 256
CONNECT_TIMEOUT_S = 10.0
# The session acknowledgement follows the handshake frame; the vendor drops a
# connection whose handshake is not in within 10 s.
READY_TIMEOUT_S = 10.0
CLOSE_TIMEOUT_S = 1.0
# The vendor closes a stream that stops sending audio, so silence is sent
# while no audio arrives: after SILENCE_AFTER_S without a write, one
# SILENCE_CHUNK_MS chunk per chunk length, which keeps it at real time.
SILENCE_AFTER_S = 0.5
SILENCE_CHUNK_MS = 100

# Base-class buffer kept while disconnected. It is sent in one burst after a
# reconnect, and the vendor refuses audio more than 5 s ahead of real time,
# so it holds well under that; older audio is dropped first.
AUDIO_BUFFER_BYTE_LIMIT = 2000 * BYTES_PER_MS

DEFAULT_FINALIZE_TIMEOUT_MS = 2000
# 0 retries for ever; a positive limit ends in a fatal error.
DEFAULT_RECONNECT_MAX_ATTEMPTS = 0
DEFAULT_RECONNECT_DELAY_MS = 500
RECONNECT_MAX_DELAY_S = 4.0
# Three sessions in a row that close this soon after opening are fatal.
FAST_CLOSE_S = 1.0
FAST_CLOSE_LIMIT = 3

# HTTP statuses on the upgrade that can never succeed on retry.
FATAL_HTTP_STATUSES = frozenset({400, 401, 402, 403, 404})
# 1008: an invalid request or a streaming-policy failure; the same request
# fails the same way again. 1011 (server) and 1013 (rate limit) are retried.
FATAL_CLOSE_CODES = frozenset({1008})
# Vendor error types and codes that the same request meets on every retry.
FATAL_ERROR_TYPES = frozenset(
    {"authentication_error", "permission_error", "invalid_request_error"}
)
FATAL_ERROR_CODES = frozenset(
    {"invalid_api_key", "billing_not_configured", "model_not_found"}
)

MAX_KEYWORDS = 1000
MAX_KEYWORD_LENGTH = 200
MAX_LANGUAGE_BIAS = 25

# Handshake fields this extension sets itself; a caller value is dropped.
PINNED_HANDSHAKE = {
    "mode": "ENDPOINTING",
    "audioEncoding": AUDIO_ENCODING,
    "partialMode": "CUMULATIVE",
    "emitAudioProgress": False,
}
# Local keys, never sent to the vendor.
LOCAL_KEYS = frozenset({"api_key", "url"})

# The vendor takes language names; codes are mapped to them.
LANGUAGE_NAMES = {
    "ar": "Arabic",
    "bn": "Bengali",
    "de": "German",
    "en": "English",
    "es": "Spanish",
    "fil": "Tagalog",
    "fr": "French",
    "he": "Hebrew",
    "hi": "Hindi",
    "id": "Indonesian",
    "it": "Italian",
    "iw": "Hebrew",
    "ja": "Japanese",
    "kn": "Kannada",
    "ko": "Korean",
    "mr": "Marathi",
    "ms": "Malay",
    "nl": "Dutch",
    "pl": "Polish",
    "pt": "Portuguese",
    "ta": "Tamil",
    "te": "Telugu",
    "th": "Thai",
    "tl": "Tagalog",
    "tr": "Turkish",
    "vi": "Vietnamese",
    "zh": "Mandarin Chinese",
}
# The language reported in results for a single biased language.
REPORTED_LANGUAGE = {
    "Arabic": "ar-SA",
    "Bengali": "bn-IN",
    "Dutch": "nl-NL",
    "English": "en-US",
    "French": "fr-FR",
    "German": "de-DE",
    "Hebrew": "he-IL",
    "Hindi": "hi-IN",
    "Indonesian": "id-ID",
    "Italian": "it-IT",
    "Japanese": "ja-JP",
    "Kannada": "kn-IN",
    "Korean": "ko-KR",
    "Malay": "ms-MY",
    "Mandarin Chinese": "zh-CN",
    "Marathi": "mr-IN",
    "Polish": "pl-PL",
    "Portuguese": "pt-BR",
    "Spanish": "es-ES",
    "Tagalog": "fil-PH",
    "Tamil": "ta-IN",
    "Telugu": "te-IN",
    "Thai": "th-TH",
    "Turkish": "tr-TR",
    "Vietnamese": "vi-VN",
}
