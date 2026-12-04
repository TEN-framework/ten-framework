"""Regressions for the continuation review: socket close, commit/final
ordering, Router fields kept out of logs."""

import asyncio
import json
from unittest.mock import AsyncMock, MagicMock

import pytest

from websockets.exceptions import ConnectionClosedError, ConnectionClosedOK
from websockets.frames import Close

from speko_asr_python.client import SpekoASRClient, SpekoContinuationError
from speko_asr_python.continuation_compat import CanonicalEvent
from test_continuation import BLOCK, FakeRelay, block, relay
from speko_asr_python.continuation_compat import (
    ClientWebSocketResponse,
    relay_error,
)


class HangingConnection:
    """A websockets connection whose closing handshake never completes."""

    def __init__(self):
        self.transport = MagicMock()
        self.close_started = asyncio.Event()

    async def close(self):
        self.close_started.set()
        await asyncio.Event().wait()


@pytest.mark.asyncio
async def test_close_aborts_the_transport_inside_the_session_s_one_second():
    connection = HangingConnection()
    adapter = ClientWebSocketResponse(connection)
    loop = asyncio.get_running_loop()
    started = loop.time()
    # The continuation module gives close() 1 s; it must not be cancelled
    # there with the socket still open.
    await asyncio.wait_for(adapter.close(), 1.0)
    assert loop.time() - started < 0.9
    connection.transport.abort.assert_called_once()


@pytest.mark.asyncio
async def test_a_cancelled_close_still_aborts_the_transport():
    connection = HangingConnection()
    adapter = ClientWebSocketResponse(connection)
    task = asyncio.create_task(adapter.close())
    await connection.close_started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    connection.transport.abort.assert_called_once()


def test_relay_errors_never_carry_the_router_message():
    error = relay_error(
        {"error": {"code": "provider_unavailable", "message": "SECRET-MARK"}}
    )
    assert "SECRET-MARK" not in str(error)
    assert error.code == "provider_unavailable"
    assert relay_error({"error": {"code": "bad code\n"}}).code == ""


class ClosingConnection:
    """A peer that ends the socket while a write is under way."""

    def __init__(self, send_error):
        self.send_error = send_error
        self.transport = MagicMock()

    async def send(self, _data):
        raise self.send_error

    def __aiter__(self):
        return self._frames()

    async def _frames(self):
        if isinstance(self.send_error, ConnectionClosedOK):
            return
        raise self.send_error
        yield  # pragma: no cover

    async def close(self):
        return None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "send_error, clean",
    [
        (ConnectionClosedOK(Close(1000, ""), Close(1000, ""), True), True),
        (ConnectionClosedError(None, None), False),
    ],
)
async def test_a_clean_close_met_by_a_write_stays_clean(send_error, clean):
    adapter = ClientWebSocketResponse(ClosingConnection(send_error))
    with pytest.raises(ConnectionResetError):
        await adapter.send_bytes(b"\x00\x00")
    async for _ in adapter:
        pass
    assert adapter.clean_close is clean


@pytest.mark.asyncio
async def test_no_continuation_without_commit_ids():
    fake = FakeRelay(commit_ids=False)
    async with relay(fake) as origin:
        client = SpekoASRClient(
            api_key="key",
            base_url=origin,
            configure={"type": "session.configure"},
            ready_timeout_sec=2,
            finalize_timeout_sec=2,
            on_event=AsyncMock(),
            on_disconnect=AsyncMock(),
            continuation=True,
        )
        await client.connect()
        try:
            # Replayed id-less commits could answer later finalizes.
            assert client.continuing is False
        finally:
            await client.close()


@pytest.mark.asyncio
async def test_a_stop_during_the_backoff_opens_no_new_socket():
    backing_off = asyncio.Event()

    async def before_redial():
        backing_off.set()
        await asyncio.sleep(0.3)

    fake = FakeRelay(
        drop=lambda conn, event, info: conn == 0
        and event == "bytes"
        and info == 5 * BLOCK
    )
    async with relay(fake) as origin:
        client = SpekoASRClient(
            api_key="key",
            base_url=origin,
            configure={"type": "session.configure"},
            ready_timeout_sec=2,
            finalize_timeout_sec=2,
            on_event=AsyncMock(),
            on_disconnect=AsyncMock(),
            continuation=True,
            before_redial=before_redial,
        )
        await client.connect()
        assert client.continuing
        for value in range(1, 8):
            await client.send_audio(block(value))
            await asyncio.sleep(0.005)
        await asyncio.wait_for(backing_off.wait(), 5)
        await client.close()
        await asyncio.sleep(0.6)
    assert len(fake.dials) == 1


@pytest.mark.asyncio
async def test_a_clean_close_on_the_first_replay_write_stays_clean():
    # _resume's first write meets the peer's completed close, then the
    # session closes that socket itself before the reader sees it end.
    ok = ConnectionClosedOK(Close(1000, ""), Close(1000, ""), True)
    adapter = ClientWebSocketResponse(ClosingConnection(ok))
    with pytest.raises(ConnectionResetError):
        await adapter.send_bytes(b"\x00\x00")
    await adapter.close()
    async for _ in adapter:
        pass
    assert adapter.clean_close is True


@pytest.mark.asyncio
async def test_a_stop_between_the_backoff_and_the_handshake_opens_no_socket():
    from speko_asr_python.continuation import DialCancelled, DialUnknown

    client = SpekoASRClient(
        api_key="key",
        base_url="http://127.0.0.1:1",
        configure={},
        ready_timeout_sec=1,
        finalize_timeout_sec=1,
        on_event=AsyncMock(),
        on_disconnect=AsyncMock(),
        continuation=True,
    )
    opened_while_stopping = []

    async def open_socket(key):
        opened_while_stopping.append(client._closing)
        raise OSError("no handshake here")

    async def before_redial():
        # Stop lands after the backoff's own check. Before Python 3.12 the
        # handshake runs as its own task, which starts after this callback;
        # from 3.12 it runs inline, before it. Either way no socket may open
        # once stop has landed.
        asyncio.get_running_loop().call_soon(client.stop_redials)

    client._open_socket = open_socket
    client.before_redial = before_redial
    with pytest.raises((DialCancelled, DialUnknown)):
        await client._dial("{}", "key", lambda: False)
    await asyncio.sleep(0)
    assert client._closing
    assert True not in opened_while_stopping
