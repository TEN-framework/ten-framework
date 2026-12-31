"""Blaze input_text.append text and nonempty binary PCM audio frames."""

import json

from .base import ConnectionObserver


class BlazeObserver(ConnectionObserver):
    def text_context(self, raw, request_id):
        # session.update and input_text.flush are control frames, never text.
        if not isinstance(raw, str):
            return None
        message = json.loads(raw)
        text = message.get("text")
        if (
            message.get("type") == "input_text.append"
            and isinstance(text, str)
            and text.strip()
        ):
            # One utterance is in flight per Blaze session.
            return request_id
        return None

    def audio_context(self, raw):
        # Blaze events are JSON text frames; only binary frames carry PCM.
        if isinstance(raw, bytes) and raw:
            return self.active_context
        return None
