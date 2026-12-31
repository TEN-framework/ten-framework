"""Caller audio waiting to be sent to Prism, in whole 40 ms chunks."""

import array
import math
import sys
import time

from .config import INPUT_SAMPLE_RATE, SAMPLE_WIDTH

# 40 ms, as Rime's own client sends: audio goes out as it arrives.
INPUT_CHUNK_BYTES = INPUT_SAMPLE_RATE * SAMPLE_WIDTH * 40 // 1000
INPUT_CHUNK_SECONDS = 0.04
# With no caller audio for this long, silence keeps the stream going.
SILENCE_AFTER_SECONDS = 0.1
# Kept while no conversation takes audio; the newest speech matters most.
MAX_INPUT_BACKLOG_BYTES = INPUT_SAMPLE_RATE * SAMPLE_WIDTH * 5


def rms(pcm: bytes) -> float:
    """Root mean square of little-endian PCM16 samples."""
    samples = array.array("h")
    samples.frombytes(pcm[: len(pcm) - len(pcm) % SAMPLE_WIDTH])
    if sys.byteorder == "big":
        samples.byteswap()
    if not samples:
        return 0.0
    return math.sqrt(sum(sample * sample for sample in samples) / len(samples))


class InputAudio:
    """A bounded backlog of caller audio and when it last grew or shrank."""

    def __init__(self) -> None:
        self.buffer = bytearray()
        self.real_audio_at = 0.0
        self.sent_at = 0.0

    def append(self, pcm: bytes) -> None:
        if len(pcm) % SAMPLE_WIDTH:
            raise ValueError("input must contain whole PCM16 samples")
        self.buffer.extend(pcm)
        self.real_audio_at = time.monotonic()
        excess = len(self.buffer) - MAX_INPUT_BACKLOG_BYTES
        if excess > 0:
            del self.buffer[: excess + excess % SAMPLE_WIDTH]

    def full_chunk(self) -> bool:
        return len(self.buffer) >= INPUT_CHUNK_BYTES

    def take(self, size: int = INPUT_CHUNK_BYTES) -> bytes:
        """Up to size bytes, oldest first, padded with silence to a chunk."""
        chunk = bytes(self.buffer[:size])
        del self.buffer[:size]
        self.sent_at = time.monotonic()
        return chunk.ljust(INPUT_CHUNK_BYTES, b"\0")

    def tail_due(self) -> bool:
        """Whether the caller went quiet and the next chunk is due."""
        now = time.monotonic()
        quiet = now - self.real_audio_at >= SILENCE_AFTER_SECONDS
        return quiet and now - self.sent_at >= INPUT_CHUNK_SECONDS

    def clear(self) -> None:
        self.buffer.clear()
