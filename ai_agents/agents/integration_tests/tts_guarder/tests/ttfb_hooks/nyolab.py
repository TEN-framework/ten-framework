"""NyoLab NRSP text frames and request_seq-tagged binary PCM frames."""

import json
import struct

from .base import ConnectionObserver

# Binary audio frame header: [u32 request_seq][u32 audio_offset_ms], big-endian.
AUDIO_HEADER = struct.Struct(">II")


class NyoLabObserver(ConnectionObserver):
    def __init__(self, reference):
        super().__init__(reference)
        self.context_by_seq = {}

    def text_context(self, raw, request_id):
        if not isinstance(raw, str):
            return None
        message = json.loads(raw)
        if message.get("type") == "text" and message.get("text", "").strip():
            return message.get("request_id")
        return None

    def audio_context(self, raw):
        if isinstance(raw, str):
            message = json.loads(raw)
            if message.get("type") == "audio_start":
                seq = message.get("request_seq")
                context = message.get("request_id") or self.active_context
                if isinstance(seq, int) and context is not None:
                    self.context_by_seq[seq] = context
            return None
        if len(raw) <= AUDIO_HEADER.size:
            return None
        seq, _ = AUDIO_HEADER.unpack_from(raw)
        return self.context_by_seq.get(seq, self.active_context)
