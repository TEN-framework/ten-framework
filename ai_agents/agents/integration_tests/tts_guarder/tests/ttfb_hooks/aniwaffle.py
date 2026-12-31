"""Aniwaffle text events and base64 PCM audio events."""

import base64
import json

from .base import ConnectionObserver


class AniwaffleObserver(ConnectionObserver):
    def __init__(self, reference):
        super().__init__(reference)
        self.audio_bytes = 0

    def text_context(self, raw, request_id):
        # start/flush/stop are control events, never text.
        message = json.loads(raw)
        if message.get("event") == "text" and message.get("text", "").strip():
            # A connection carries exactly one request.
            return request_id
        return None

    def audio_context(self, raw):
        # usage/finish/error events carry no audio.
        message = json.loads(raw) if raw else {}
        if message.get("event") != "audio":
            return None
        audio = base64.b64decode(message["audio"], validate=True)
        self.audio_bytes += len(audio)
        # Audio starts with the first whole frame; an event may end inside one.
        if not audio or self.audio_bytes < 2 * message.get("channels", 1):
            return None
        return self.active_context
