"""Configuration and fixed PCM formats for Prism conversations."""

from typing import Any
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator

MODEL = "prism"
INPUT_SAMPLE_RATE = 16000
OUTPUT_SAMPLE_RATE = 24000
SAMPLE_WIDTH = 2
CHANNELS = 1
# Prism counts every word as an interruption by default, so "uh-huh" would cut
# a reply off. These let it keep talking; any other word still interrupts. An
# empty list in params restores the provider's own behaviour.
DEFAULT_ACKNOWLEDGMENT_PHRASES = [
    "uh-huh",
    "uh huh",
    "mm-hm",
    "mhm",
    "mm hmm",
    "yeah",
    "right",
    "okay",
    "ok",
]
# Prism refuses a whole session.update for one field it does not know, so only
# these are passed on. Anything else is dropped with a warning.
SESSION_PARAMS = ("speed", "truncation")
TURN_PARAMS = (
    "interrupt_response",
    "interrupt_min_words",
    "interrupt_phrases",
    "acknowledgment_phrases",
    "eagerness",
    "prism_end_of_turn_timeout_ms",
    "end_of_turn_min_silence_ms",
)
# Fixed by the first update of a conversation; Prism refuses a change later.
FIXED_TURN_PARAMS = (
    "eagerness",
    "prism_end_of_turn_timeout_ms",
    "end_of_turn_min_silence_ms",
)


class RimeRealtimeConfig(BaseModel):
    """Backend credentials, session settings, and bounded connection policy."""

    model_config = ConfigDict(extra="forbid")

    api_key: SecretStr = SecretStr("")
    endpoint: str = "wss://prism.api.rime.ai/v1/realtime"
    voice: str = "aurora"
    prompt: str = ""
    # Prism settings passed on by name: speed, truncation, turn_detection.
    params: dict[str, Any] = {}  # pydantic copies it per instance
    # Bounds the WebSocket upgrade and the first session.update of each
    # connection.
    startup_timeout: float = Field(default=10.0, gt=0, le=120)
    # Failed connections in a row that are tried again before the session
    # ends. Authentication and protocol refusals are never tried again.
    retries: int = Field(default=4, ge=0, le=10)

    @field_validator("endpoint")
    @classmethod
    def validate_endpoint(cls, value: str) -> str:
        """Accept TLS endpoints and local WebSocket test servers."""
        parsed = urlsplit(value)
        # Accessing port validates numeric syntax and the TCP port range.
        _ = parsed.port
        local = parsed.hostname in {"localhost", "127.0.0.1", "::1"}
        if (
            not parsed.hostname
            or parsed.username
            or parsed.password
            or parsed.query
            or parsed.fragment
            or any(character.isspace() for character in value)
            or parsed.scheme not in ({"ws", "wss"} if local else {"wss"})
        ):
            raise ValueError(
                "endpoint must be a WebSocket URL without credentials or query"
            )
        return value

    def unsupported_params(self) -> list[str]:
        known = {*SESSION_PARAMS, "turn_detection", "model"}
        names = [name for name in self.params if name not in known]
        turn = self.params.get("turn_detection")
        if isinstance(turn, dict):
            names += [
                f"turn_detection.{key}"
                for key in turn
                if key not in TURN_PARAMS
            ]
        elif turn is not None:
            names.append("turn_detection")
        if self.params.get("model") not in (None, "", MODEL):
            names.append("model")
        return sorted(names)

    def turn_detection(self, *, first: bool) -> dict[str, Any]:
        given = self.params.get("turn_detection")
        given = given if isinstance(given, dict) else {}
        settings: dict[str, Any] = {
            "acknowledgment_phrases": list(DEFAULT_ACKNOWLEDGMENT_PHRASES),
        }
        settings |= {key: given[key] for key in TURN_PARAMS if key in given}
        if not first:
            for key in FIXED_TURN_PARAMS:
                settings.pop(key, None)
        return settings

    def interrupts(self) -> bool:
        """Whether caller speech stops a reply that starts now."""
        turn = self.turn_detection(first=True)
        return turn.get("interrupt_response", True) is not False

    def session(
        self, *, tools: list[dict[str, Any]], first: bool
    ) -> dict[str, Any]:
        """The settings Prism takes. A later update leaves out fixed ones."""
        session: dict[str, Any] = {
            "voice": self.voice,
            "instructions": self.prompt,
            "tools": tools,
            "turn_detection": self.turn_detection(first=first),
        }
        for key in SESSION_PARAMS:
            if self.params.get(key) is not None:
                session[key] = self.params[key]
        if first:
            session["prism_client_caps"] = ["playback_drained"]
        return session
