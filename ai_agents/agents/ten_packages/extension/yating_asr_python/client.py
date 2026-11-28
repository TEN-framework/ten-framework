import asyncio
import json
import os
import time
from typing import Any

import aiohttp

from .config import YatingASRConfig, safe_error


class YatingClientError(Exception):
    def __init__(
        self,
        code: str,
        message: str,
        *,
        retryable: bool,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.retryable = retryable


class YatingConnectionClosed(YatingClientError):
    def __init__(self, code: int | None, *, normal: bool) -> None:
        super().__init__(
            str(code or "connection_closed"),
            "Yating ASR WebSocket closed",
            retryable=True,
        )
        self.close_code = code
        self.normal = normal


class YatingASRClient:
    """One token request and one Yating WebSocket connection.

    Reconnect ownership deliberately stays in the TEN extension. A client is
    never reused after close, which also prevents one-time token reuse.
    """

    def __init__(
        self,
        config: YatingASRConfig,
        *,
        session: aiohttp.ClientSession | None = None,
    ) -> None:
        self.config = config
        self._session = session
        self._owns_session = session is None
        self._ws: aiohttp.ClientWebSocketResponse | None = None
        self.ready = False
        self.closing = False
        self.token_latency_ms = 0
        self.ready_latency_ms = 0

    @property
    def is_ready(self) -> bool:
        return (
            self.ready
            and not self.closing
            and self._ws is not None
            and not self._ws.closed
        )

    async def connect(self) -> None:
        if self.is_ready:
            return
        if (
            os.environ.get("YATING_ASR_TEST_MODE") == "offline"
            and self._session is None
        ):
            raise YatingClientError(
                "offline_test_network_blocked",
                "Network transport is disabled by YATING_ASR_TEST_MODE",
                retryable=False,
            )
        self.closing = False
        timeout_seconds = self.config.connect_timeout_ms / 1000
        if self._session is None:
            self._session = aiohttp.ClientSession()

        token_started = time.monotonic()
        token = await self._request_token(timeout_seconds)
        self.token_latency_ms = int((time.monotonic() - token_started) * 1000)

        ready_started = time.monotonic()
        try:
            assert self._session is not None
            self._ws = await asyncio.wait_for(
                self._session.ws_connect(
                    self.config.url,
                    params={"token": token},
                    max_msg_size=4 * 1024 * 1024,
                ),
                timeout=timeout_seconds,
            )
            event = await asyncio.wait_for(
                self.receive_event(), timeout=timeout_seconds
            )
            status = event.get("status")
            if status == "error":
                raise YatingClientError(
                    "pipeline_error",
                    str(event.get("detail") or "Yating rejected the pipeline"),
                    retryable=False,
                )
            if status != "ok":
                raise YatingClientError(
                    "invalid_ready_response",
                    "Expected status=ok from Yating ASR",
                    retryable=False,
                )
            self.ready = True
            self.ready_latency_ms = int(
                (time.monotonic() - ready_started) * 1000
            )
        except asyncio.TimeoutError as error:
            await self.close()
            raise YatingClientError(
                "ready_timeout",
                "Timed out waiting for Yating ASR readiness",
                retryable=True,
            ) from error
        except aiohttp.WSServerHandshakeError as error:
            await self.close()
            raise YatingClientError(
                str(error.status),
                f"Yating WebSocket upgrade failed ({error.status})",
                retryable=error.status >= 500 or error.status == 429,
            ) from error
        except (aiohttp.ClientError, OSError) as error:
            await self.close()
            raise YatingClientError(
                type(error).__name__,
                "Yating WebSocket connection failed",
                retryable=True,
            ) from error
        except BaseException:
            await self.close()
            raise

    async def _request_token(self, timeout_seconds: float) -> str:
        try:
            assert self._session is not None
            async with self._session.post(
                self.config.token_url,
                headers={
                    "key": self.config.api_key,
                    "Content-Type": "application/json",
                },
                json=self.config.token_request(),
                timeout=aiohttp.ClientTimeout(total=timeout_seconds),
            ) as response:
                status = response.status
                try:
                    payload = await response.json(content_type=None)
                except (aiohttp.ContentTypeError, json.JSONDecodeError):
                    payload = {}
        except asyncio.TimeoutError as error:
            raise YatingClientError(
                "token_timeout",
                "Timed out requesting a Yating one-time token",
                retryable=True,
            ) from error
        except (aiohttp.ClientError, OSError) as error:
            raise YatingClientError(
                type(error).__name__,
                "Yating token request failed",
                retryable=True,
            ) from error

        if status != 201:
            raise YatingClientError(
                str(status),
                f"Yating token request failed ({status})",
                retryable=status >= 500 or status in {408, 429},
            )
        if not isinstance(payload, dict):
            payload = {}
        token = payload.get("auth_token")
        if (
            payload.get("success") is False
            or not isinstance(token, str)
            or not token
        ):
            raise YatingClientError(
                "invalid_token_response",
                "Yating token response did not contain an auth_token",
                retryable=False,
            )
        return token

    async def send_bytes(self, payload: bytes) -> None:
        if not self.is_ready or self._ws is None:
            raise YatingClientError(
                "not_ready",
                "Yating ASR connection is not ready",
                retryable=True,
            )
        try:
            await self._ws.send_bytes(payload)
        except (aiohttp.ClientError, ConnectionError, OSError) as error:
            raise YatingClientError(
                type(error).__name__,
                "Failed to send audio to Yating ASR",
                retryable=True,
            ) from error

    async def receive_event(self) -> dict[str, Any]:
        if self._ws is None:
            raise YatingClientError(
                "not_connected",
                "Yating ASR WebSocket is not connected",
                retryable=True,
            )
        try:
            message = await self._ws.receive()
        except (aiohttp.ClientError, ConnectionError, OSError) as error:
            raise YatingClientError(
                type(error).__name__,
                "Failed to receive from Yating ASR",
                retryable=True,
            ) from error
        if message.type == aiohttp.WSMsgType.TEXT:
            try:
                payload = json.loads(message.data)
            except (TypeError, json.JSONDecodeError) as error:
                raise YatingClientError(
                    "invalid_json",
                    "Yating ASR returned invalid JSON",
                    retryable=False,
                ) from error
            if not isinstance(payload, dict):
                raise YatingClientError(
                    "invalid_message",
                    "Yating ASR returned a non-object message",
                    retryable=False,
                )
            return payload
        if message.type in {
            aiohttp.WSMsgType.CLOSE,
            aiohttp.WSMsgType.CLOSING,
            aiohttp.WSMsgType.CLOSED,
        }:
            code = self._ws.close_code
            raise YatingConnectionClosed(
                code, normal=code in {1000, 1001, None}
            )
        if message.type == aiohttp.WSMsgType.ERROR:
            error = self._ws.exception()
            raise YatingClientError(
                type(error).__name__ if error else "websocket_error",
                "Yating ASR WebSocket receive error",
                retryable=True,
            )
        raise YatingClientError(
            "unexpected_message",
            f"Unexpected Yating WebSocket message type: {message.type}",
            retryable=False,
        )

    async def close(self) -> None:
        self.closing = True
        self.ready = False
        websocket, self._ws = self._ws, None
        if websocket is not None:
            try:
                await websocket.close()
            except Exception:
                pass
        if self._owns_session and self._session is not None:
            session, self._session = self._session, None
            try:
                await session.close()
            except Exception:
                pass


def client_error(error: Exception) -> YatingClientError:
    if isinstance(error, YatingClientError):
        return error
    return YatingClientError(
        type(error).__name__, safe_error(error), retryable=True
    )
