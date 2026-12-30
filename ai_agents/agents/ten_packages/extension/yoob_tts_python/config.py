from typing import Any
import copy
from pathlib import Path

from pydantic import Field
from ten_ai_base import utils
from ten_ai_base.tts2_http import AsyncTTS2HttpConfig

YOOB_SAMPLE_RATE = 48000
DEFAULT_BASE_URL = "https://tts-api.yoob.com/v1"

YOOB_DEFAULT_PARAMS = {
    "model": "yoob-tts-1",
    "voice": "w1243",
    "quality": "best",
}

# Fields the request body never carries.
_NOT_SENT = (
    "api_key",
    "base_url",
    "input",
    "text",
    "stream",
    "response_format",
)


class YoobTTSConfig(AsyncTTS2HttpConfig):
    """Yoob TTS config. `params` other than the key and base URL go into the
    request body as they are (voice, quality, instructions, speed, seed, ...).
    """

    dump: bool = Field(default=False, description="Yoob TTS dump")
    dump_path: str = Field(
        default_factory=lambda: str(Path(__file__).parent / "yoob_tts_in.pcm"),
        description="Yoob TTS dump path",
    )
    # A plain default (pydantic copies it per instance) keeps type
    # checkers reading `params` as a dict.
    params: dict[str, Any] = {}

    def update_params(self) -> None:
        for key, value in YOOB_DEFAULT_PARAMS.items():
            if not self.params.get(key):
                self.params[key] = value
        speed = self.params.get("speed")
        if speed is not None:
            if isinstance(speed, bool) or not isinstance(
                speed, (int, float, str)
            ):
                raise ValueError("speed must be a number")
            self.params["speed"] = float(speed)

    @property
    def api_key(self) -> str:
        return str(self.params.get("api_key") or "")

    @property
    def endpoint(self) -> str:
        base_url = str(self.params.get("base_url") or DEFAULT_BASE_URL)
        return base_url.rstrip("/") + "/audio/speech"

    def request_body(self, text: str) -> dict[str, Any]:
        body = {
            key: value
            for key, value in self.params.items()
            if key not in _NOT_SENT and value is not None and value != ""
        }
        body["input"] = text
        body["stream"] = True
        body["response_format"] = "pcm"
        return body

    def to_str(self, sensitive_handling: bool = True) -> str:
        if not sensitive_handling:
            return f"{self}"
        config = copy.deepcopy(self)
        if config.params.get("api_key"):
            config.params["api_key"] = utils.encrypt(config.params["api_key"])
        return f"{config}"

    def validate(self) -> None:
        if not self.api_key:
            raise ValueError("API key is required for Yoob TTS")
        if not self.params.get("voice"):
            raise ValueError("voice is required for Yoob TTS")
        speed = self.params.get("speed")
        if speed is not None and not 0.5 <= float(speed) <= 2.0:
            # Also refuses NaN and infinities.
            raise ValueError("speed must be between 0.5 and 2.0")
