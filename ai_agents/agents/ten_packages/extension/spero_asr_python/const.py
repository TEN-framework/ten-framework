#
# This file is part of TEN Framework, an open source project.
# Licensed under the Apache License, Version 2.0.
# See the LICENSE file for more information.
#
"""Constants for Spero ASR extension."""

EXTENSION_NAME = "spero_asr_python"
MODULE_NAME_ASR = "asr"
DUMP_FILE_NAME = "spero_asr_in.pcm"

# Cap on the buffered-audio-frames byte size when the connection is down so a
# long outage cannot grow memory unbounded.
AUDIO_BUFFER_BYTE_LIMIT = 10 * 1024 * 1024  # 10 MB
RECONNECT_MAX_ATTEMPTS = 10

SPERO_DEFAULT_WS_URL = "wss://api.spero.audio/v1/audio/stream"
SPERO_DEFAULT_MODEL = "odesa-1-pro"
SPERO_SUPPORTED_MODELS = ("odesa-1-pro", "odesa-1-fast", "odesa-1-mini")

SPERO_DEFAULT_LANGUAGE = "en"
SPERO_DEFAULT_TRANSCRIPTION_MODE = "verbatim"
SPERO_TRANSCRIPTION_MODES = ("verbatim", "clean", "verbatim_latin")

SPERO_SAMPLE_RATE = 16000
SPERO_CHANNELS = 1
SPERO_BITS_PER_SAMPLE = 16

VAD_SILENCE_MS_MIN = 200
VAD_SILENCE_MS_MAX = 3000
VAD_SILENCE_MS_DEFAULT = 600

PARTIAL_MS_MIN = 150
PARTIAL_MS_MAX = 2000
PARTIAL_MS_DEFAULT = 320

VAD_RMS_MIN = 0.001
VAD_RMS_MAX = 0.2
VAD_RMS_DEFAULT = 0.012

MAX_TURN_S_MIN = 3.0
MAX_TURN_S_MAX = 30.0
MAX_TURN_S_DEFAULT = 16.0

# Spero WebSocket close codes
SPERO_CLOSE_BAD_REQUEST = 4400
SPERO_CLOSE_UNAUTHORIZED = 4401
SPERO_CLOSE_PAYMENT_REQUIRED = 4402
SPERO_CLOSE_RATE_LIMITED = 4429
SPERO_CLOSE_UNAVAILABLE = 4503

FATAL_CLOSE_CODES = frozenset(
    {
        SPERO_CLOSE_BAD_REQUEST,
        SPERO_CLOSE_UNAUTHORIZED,
        SPERO_CLOSE_PAYMENT_REQUIRED,
    }
)
FATAL_HTTP_CODES = frozenset({400, 401, 402, 403})
RETRYABLE_CLOSE_CODES = frozenset(
    {
        SPERO_CLOSE_RATE_LIMITED,
        SPERO_CLOSE_UNAVAILABLE,
    }
)
