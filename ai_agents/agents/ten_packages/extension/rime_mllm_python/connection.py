"""One Prism WebSocket, which carries exactly one Prism conversation."""

import asyncio
import contextlib
import json
from collections.abc import AsyncIterator
from typing import Any

import aiohttp

CLOSE_TIMEOUT_SECONDS = 2
# Prism closes the socket, with no error, on a client frame over 1 MiB.
MAX_FRAME_BYTES = 1024 * 1024
MAX_RECEIVE_BYTES = 16 * 1024 * 1024
# Upgrade refusals a retry would only repeat.
FATAL_HTTP_STATUSES = {400, 401, 403, 404}


class PrismError(Exception):
    """Prism refused the connection or ended the conversation."""

    def __init__(
        self,
        code: str,
        *,
        fatal: bool = False,
        correlation_id: str = "",
        param: str = "",
    ):
        # Only stable fields: Prism's own message can repeat what was sent.
        super().__init__(f"{code}{f' at {param}' if param else ''}")
        self.code = code
        self.fatal = fatal
        self.correlation_id = correlation_id


class RedirectRefusedError(Exception):
    """The upgrade was answered with a redirect, which is never followed."""


async def _refuse_redirect(*_: Any) -> None:
    # aiohttp follows a redirect answering the upgrade, dropping only
    # Authorization and only when the origin changes. The endpoint is checked
    # once, so a redirect would take the request id, and then the caller's
    # audio, somewhere that check never saw. Prism has no reason to redirect.
    raise RedirectRefusedError


class FrameTooLargeError(Exception):
    """A frame Prism would answer by closing the socket."""


def error_from_event(
    event: dict[str, Any], *, fatal: bool = False
) -> PrismError:
    error = event.get("error")
    error = error if isinstance(error, dict) else {}
    return PrismError(
        str(error.get("code") or "unknown"),
        fatal=fatal,
        correlation_id=str(error.get("correlation_id") or ""),
        param=str(error.get("param") or ""),
    )


class PrismConnection:
    """Owns one socket; a new connection is a new conversation."""

    def __init__(self, url: str, api_key: str, request_id: str, timeout: float):
        self._url = url
        self._timeout = timeout
        self._headers = {
            "Authorization": f"Bearer {api_key}",
            "x-request-id": request_id,
        }
        self._session: aiohttp.ClientSession | None = None
        self._ws: Any = None
        self._write = asyncio.Lock()

    @property
    def close_code(self) -> int | None:
        return None if self._ws is None else self._ws.close_code

    async def connect(self) -> None:
        trace = aiohttp.TraceConfig()
        trace.on_request_redirect.append(_refuse_redirect)
        self._session = aiohttp.ClientSession(trace_configs=[trace])
        try:
            self._ws = await asyncio.wait_for(
                self._session.ws_connect(
                    self._url,
                    headers=self._headers,
                    max_msg_size=MAX_RECEIVE_BYTES,
                    autoping=True,
                ),
                self._timeout,
            )
        except aiohttp.WSServerHandshakeError as exc:
            raise PrismError(
                f"http_{exc.status}",
                fatal=exc.status in FATAL_HTTP_STATUSES,
            ) from None
        except asyncio.TimeoutError:
            raise PrismError("connect_timeout") from None
        except RedirectRefusedError:
            raise PrismError("redirect_refused", fatal=True) from None

    async def events(self) -> AsyncIterator[dict[str, Any]]:
        if self._ws is None:
            return
        async for frame in self._ws:
            if frame.type != aiohttp.WSMsgType.TEXT:
                continue
            try:
                event = json.loads(frame.data)
            except json.JSONDecodeError:
                continue
            if isinstance(event, dict) and isinstance(event.get("type"), str):
                yield event

    async def send(self, event: dict[str, Any]) -> None:
        if self._ws is None or self._ws.closed:
            raise ConnectionError("not connected")
        text = json.dumps(event)
        if len(text.encode()) >= MAX_FRAME_BYTES:
            raise FrameTooLargeError
        async with self._write:
            await self._ws.send_str(text)

    async def close(self) -> None:
        if self._ws is not None and not self._ws.closed:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(self._ws.close(), CLOSE_TIMEOUT_SECONDS)
        if self._session is not None:
            await self._session.close()
