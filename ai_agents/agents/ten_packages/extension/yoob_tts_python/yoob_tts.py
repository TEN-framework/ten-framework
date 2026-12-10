#
# This file is part of TEN Framework, an open source project.
# Licensed under the Apache License, Version 2.0.
# See the LICENSE file for more information.
#
import json
from typing import Any, AsyncIterator, Tuple

from httpx import AsyncClient, Limits, Timeout

from ten_ai_base.const import LOG_CATEGORY_VENDOR
from ten_ai_base.struct import TTS2HttpResponseEventType
from ten_ai_base.tts2_http import AsyncTTS2HttpClient
from ten_runtime import AsyncTenEnv

from .config import YoobTTSConfig

# HTTP statuses (and API error codes) a retry with the same key cannot fix.
_INVALID_KEY_STATUS = {401, 403}
_INVALID_KEY_CODES = {"invalid_api_key", "key_expired", "key_scope"}


def _error_message(status: int, body: bytes) -> tuple[str, str]:
    """The API's error code and message, from its OpenAI-shaped body."""
    code, message = "", body.decode("utf-8", "replace")[:500]
    try:
        error = json.loads(body).get("error") or {}
        code = str(error.get("code") or "")
        message = str(error.get("message") or message)
    except Exception:
        pass
    return code, f"HTTP {status} {code}: {message}".replace("  ", " ")


class YoobTTSClient(AsyncTTS2HttpClient):
    def __init__(self, config: YoobTTSConfig, ten_env: AsyncTenEnv):
        super().__init__()
        self.config = config
        self.ten_env: AsyncTenEnv = ten_env
        self._is_cancelled = False
        self.endpoint = config.endpoint
        self.headers = {
            "Authorization": f"Bearer {config.api_key}",
            "Content-Type": "application/json",
        }
        self.client = AsyncClient(
            timeout=Timeout(timeout=30.0, connect=10.0),
            limits=Limits(
                max_connections=100,
                max_keepalive_connections=20,
                keepalive_expiry=600.0,
            ),
        )

    async def cancel(self):
        self.ten_env.log_debug("YoobTTS: cancel() called.")
        self._is_cancelled = True

    async def get(
        self, text: str, request_id: str
    ) -> AsyncIterator[Tuple[bytes | None, TTS2HttpResponseEventType]]:
        self._is_cancelled = False
        if not self.client:
            raise RuntimeError(
                f"YoobTTS: client not initialized for request_id: {request_id}."
            )

        if len(text.strip()) == 0:
            self.ten_env.log_warn(
                f"YoobTTS: empty text for request_id: {request_id}.",
                category=LOG_CATEGORY_VENDOR,
            )
            yield None, TTS2HttpResponseEventType.END
            return

        try:
            async with self.client.stream(
                "POST",
                self.endpoint,
                headers=self.headers,
                json=self.config.request_body(text),
            ) as response:
                if response.status_code != 200:
                    body = await response.aread()
                    code, error_message = _error_message(
                        response.status_code, body
                    )
                    self.ten_env.log_error(
                        f"vendor_error: {error_message} of request_id: {request_id}.",
                        category=LOG_CATEGORY_VENDOR,
                    )
                    event = (
                        TTS2HttpResponseEventType.INVALID_KEY_ERROR
                        if response.status_code in _INVALID_KEY_STATUS
                        or code in _INVALID_KEY_CODES
                        else TTS2HttpResponseEventType.ERROR
                    )
                    yield error_message.encode("utf-8"), event
                    return

                self.ten_env.log_debug(
                    f"YoobTTS: streaming x-request-id "
                    f"{response.headers.get('x-request-id', '')} "
                    f"for request_id: {request_id}.",
                    category=LOG_CATEGORY_VENDOR,
                )
                # 16-bit samples: keep an odd trailing byte for the next chunk.
                pending = b""
                async for chunk in response.aiter_bytes():
                    if self._is_cancelled:
                        self.ten_env.log_debug(
                            f"YoobTTS: cancelled, stopping stream of request_id: {request_id}."
                        )
                        yield None, TTS2HttpResponseEventType.FLUSH
                        return
                    data = pending + chunk
                    usable = len(data) - (len(data) % 2)
                    pending = data[usable:]
                    if usable:
                        yield data[:usable], TTS2HttpResponseEventType.RESPONSE

            if self._is_cancelled:
                yield None, TTS2HttpResponseEventType.FLUSH
                return
            yield None, TTS2HttpResponseEventType.END

        except Exception as e:
            error_message = str(e) or type(e).__name__
            self.ten_env.log_error(
                f"vendor_error: {error_message} of request_id: {request_id}.",
                category=LOG_CATEGORY_VENDOR,
            )
            yield error_message.encode("utf-8"), TTS2HttpResponseEventType.ERROR

    async def clean(self):
        self.ten_env.log_debug("YoobTTS: clean() called.")
        await self.client.aclose()

    def get_extra_metadata(self) -> dict[str, Any]:
        return {
            "voice": self.config.params.get("voice", ""),
            "model": self.config.params.get("model", ""),
            "quality": self.config.params.get("quality", ""),
        }
