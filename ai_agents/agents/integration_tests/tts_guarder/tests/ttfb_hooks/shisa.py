"""Shisa TTS tts.speak frames and binary PCM audio frames."""

import json

from .base import ConnectionObserver


class ShisaObserver(ConnectionObserver):
    def text_context(self, raw, request_id):
        if not isinstance(raw, str):
            return None
        try:
            message = json.loads(raw)
        except json.JSONDecodeError:
            return None
        if (
            isinstance(message, dict)
            and message.get("type") == "tts.speak"
            and str(message.get("text") or "").strip()
        ):
            # Shisa allows one synthesis at a time per session, so the
            # active speak owns every binary frame until it completes.
            return request_id
        return None

    def audio_context(self, raw):
        # Control events (session/audio start/done/usage/error) are JSON
        # text; audio is raw binary PCM.
        if isinstance(raw, (bytes, bytearray)) and len(raw) > 0:
            return self.active_context
        return None
