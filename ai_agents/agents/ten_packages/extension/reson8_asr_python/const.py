MODULE_NAME_ASR = "asr"
VENDOR = "reson8"
DUMP_FILE_NAME = "reson8_asr_in.pcm"

DEFAULT_URL = "wss://api.reson8.dev/v1/speech-to-text/realtime"
DEFAULT_MODEL = "rumble-2"
MODELS = ("rumble-2", "resonant-1")

# Input audio: 16 kHz mono PCM16.
SAMPLE_RATE = 16000
BYTES_PER_MS = SAMPLE_RATE * 2 // 1000

# Audio is sent in 40 ms frames; the vendor guideline is 20-100 ms.
BATCH_BYTES = 40 * BYTES_PER_MS
# The writer holds at most 2 s of audio; send_audio waits for room.
WRITER_CAPACITY_BYTES = 2000 * BYTES_PER_MS
WRITE_DEADLINE_S = 2.0
# Vendor messages waiting for the extension; more is a connection error.
DISPATCH_CAPACITY = 256
CONNECT_TIMEOUT_S = 10.0
CLOSE_TIMEOUT_S = 1.0

# Base-class buffer kept while disconnected (about 5 minutes of audio).
AUDIO_BUFFER_BYTE_LIMIT = 10 * 1024 * 1024

DEFAULT_FINALIZE_TIMEOUT_MS = 1000
# 0 retries for ever; a positive limit ends in a fatal error.
DEFAULT_RECONNECT_MAX_ATTEMPTS = 0
DEFAULT_RECONNECT_DELAY_MS = 500
RECONNECT_MAX_DELAY_S = 4.0
# Three sessions in a row that close this soon after opening are fatal:
# the vendor accepts some invalid sessions and then closes them at once.
FAST_CLOSE_S = 1.0
FAST_CLOSE_LIMIT = 3

# Upgrade statuses that can never succeed on retry.
# A redirect is never followed (`recognition.py`), and retrying meets it again.
REDIRECT_HTTP_STATUSES = frozenset({300, 301, 302, 303, 307, 308})
FATAL_HTTP_STATUSES = (
    frozenset({400, 401, 402, 403, 404}) | REDIRECT_HTTP_STATUSES
)

MAX_PHRASES = 250
MAX_PHRASE_LENGTH = 255

# Pinned by the extension; a caller value is dropped with a warning,
# because a wrong one fails silently on the vendor side.
PINNED_QUERY = {
    "encoding": "pcm_s16le",
    "sample_rate": str(SAMPLE_RATE),
    "channels": "1",
    "include_interim": "true",
    "include_timestamps": "true",
    "include_language": "true",
}
# Local keys, never sent in the query string.
LOCAL_KEYS = frozenset({"api_key", "url", "headers"})
# Accepted by the vendor but not supported by this extension in v1.
DROPPED_KEYS = frozenset({"diarize", "max_speakers"})

RUMBLE_LANGUAGES = frozenset(
    [
        "af",
        "ar",
        "az",
        "be",
        "bg",
        "bn",
        "bs",
        "ca",
        "ceb",
        "cs",
        "da",
        "de",
        "el",
        "en",
        "es",
        "et",
        "eu",
        "fa",
        "fi",
        "fil",
        "fr",
        "fy",
        "gl",
        "hi",
        "hr",
        "hu",
        "id",
        "is",
        "it",
        "ja",
        "jv",
        "ko",
        "lt",
        "lv",
        "mk",
        "mr",
        "ms",
        "mt",
        "nb",
        "nl",
        "pl",
        "pt",
        "ro",
        "ru",
        "sk",
        "sl",
        "sq",
        "sr",
        "sv",
        "ta",
        "th",
        "tr",
        "uk",
        "vi",
        "yue",
        "zh",
    ],
)
RESONANT_LANGUAGES = frozenset(
    ["de", "en", "es", "fr", "fy", "it", "nl", "pl", "pt", "sv"],
)
MODEL_LANGUAGES = {
    "rumble-2": RUMBLE_LANGUAGES,
    "resonant-1": RESONANT_LANGUAGES,
}

# Caller spellings the vendor knows under another code.
LANGUAGE_ALIASES = {"no": "nb", "tl": "fil", "zh-hk": "yue", "zh-tw": "yue"}

# Vendor codes reported in results as BCP-47.
REPORTED_LANGUAGE = {
    "ar": "ar-AE",
    "de": "de-DE",
    "en": "en-US",
    "es": "es-ES",
    "fr": "fr-FR",
    "hi": "hi-IN",
    "it": "it-IT",
    "ja": "ja-JP",
    "ko": "ko-KR",
    "nl": "nl-NL",
    "pl": "pl-PL",
    "pt": "pt-PT",
    "ru": "ru-RU",
    "sv": "sv-SE",
    "yue": "zh-HK",
    "zh": "zh-CN",
}
