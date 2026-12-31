#
# This file is part of TEN Framework, an open source project.
# Licensed under the Apache License, Version 2.0.
# See the LICENSE file for more information.
#

import asyncio
import json
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from websockets.exceptions import ConnectionClosedOK, ConnectionClosedError
from websockets.frames import Close

from ..extension import SonioxASRExtension
from ..websocket import SonioxWebsocketClient, SonioxWebsocketEvents

from asr_standalone_test_env import configure_mock_ten_env_for_asr_on_init


def _connection_closed_ok(code: int = 1000, reason: str = "OK"):
    return ConnectionClosedOK(Close(code, reason), Close(code, reason), True)


def _connection_closed_error(code: int = 1006, reason: str = "abnormal"):
    return ConnectionClosedError(Close(code, reason), None)


def test_is_normal_websocket_close_ok():
    assert (
        SonioxASRExtension._is_normal_websocket_close(_connection_closed_ok())
        is True
    )
    assert (
        SonioxWebsocketClient.is_normal_close(_connection_closed_ok()) is True
    )


def test_is_normal_websocket_close_rejects_abnormal():
    assert (
        SonioxASRExtension._is_normal_websocket_close(
            _connection_closed_error()
        )
        is False
    )


def test_is_normal_websocket_close_accepts_going_away_1001():
    """Completed 1001 handshakes are not ASR failures."""
    going_away = _connection_closed_ok(1001, "going away")
    assert isinstance(going_away, ConnectionClosedOK)
    assert SonioxWebsocketClient.is_normal_close(going_away) is True
    assert SonioxASRExtension._is_normal_websocket_close(going_away) is True


@pytest.mark.asyncio
async def test_handle_exception_skips_error_on_normal_close():
    ext = SonioxASRExtension("test")
    ext.ten_env = MagicMock()
    configure_mock_ten_env_for_asr_on_init(ext.ten_env)
    ext.send_asr_error = AsyncMock()

    await ext._handle_exception(_connection_closed_ok())

    ext.send_asr_error.assert_not_awaited()
    ext.ten_env.log_info.assert_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("code", [1006, 1000])
async def test_handle_exception_reports_abnormal_close_as_error(code):
    ext = SonioxASRExtension("test")
    ext.ten_env = MagicMock()
    configure_mock_ten_env_for_asr_on_init(ext.ten_env)
    ext.send_asr_error = AsyncMock()

    await ext._handle_exception(_connection_closed_error(code))

    ext.send_asr_error.assert_awaited_once()
    vendor_info = ext.send_asr_error.await_args.args[1]
    assert vendor_info.code == "-1"


@pytest.mark.asyncio
async def test_handle_exception_skips_going_away_1001():
    ext = SonioxASRExtension("test")
    ext.ten_env = MagicMock()
    configure_mock_ten_env_for_asr_on_init(ext.ten_env)
    ext.send_asr_error = AsyncMock()

    await ext._handle_exception(_connection_closed_ok(1001, "going away"))

    ext.send_asr_error.assert_not_awaited()


@pytest.mark.asyncio
async def test_websocket_normal_close_emits_close_not_exception():
    """Code 1000 must fire CLOSE once and never EXCEPTION."""
    client = SonioxWebsocketClient(
        "wss://example.invalid/ws",
        json.dumps({"model": "stt-rt-preview"}),
        "test-api-key",
    )
    events: list[tuple] = []

    async def on_exception(e):
        events.append(("exception", e))

    async def on_close(code, message):
        events.append(("close", code, message))

    client.on(SonioxWebsocketEvents.EXCEPTION, on_exception)
    client.on(SonioxWebsocketEvents.CLOSE, on_close)

    e = _connection_closed_ok()
    if client.state != client.State.STOPPING and not client.is_normal_close(e):
        await client._call(SonioxWebsocketEvents.EXCEPTION, e)
    close_code, close_message = client._extract_close_info(e)
    if client.state != client.State.STOPPING:
        await client._call(
            SonioxWebsocketEvents.CLOSE, close_code, close_message
        )

    assert events == [("close", 1000, "OK")]


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ["connect", "receive"])
async def test_incomplete_handshake_reports_asr_error(phase):
    """Code 1000 with a failed handshake must reach ASR error reporting."""
    client = SonioxWebsocketClient(
        "wss://example.invalid/ws",
        json.dumps({"model": "stt-rt-preview"}),
        "test-api-key",
    )
    events: list[tuple] = []
    failure = _connection_closed_error(1000, "OK")
    ext = SonioxASRExtension("test")
    ext.ten_env = MagicMock()
    configure_mock_ten_env_for_asr_on_init(ext.ten_env)
    ext.send_asr_error = AsyncMock()

    async def on_exception(e):
        events.append(("exception", e))
        await ext._handle_exception(e)

    async def on_open(_ts):
        events.append(("open",))

    async def on_close(code, message):
        events.append(("close", code, message))

    client.on(SonioxWebsocketEvents.EXCEPTION, on_exception)
    client.on(SonioxWebsocketEvents.OPEN, on_open)
    client.on(SonioxWebsocketEvents.CLOSE, on_close)

    class FakeWs:
        async def send(self, _message):
            return None

        async def recv(self):
            raise failure

    class FakeConnectCM:
        async def __aenter__(self):
            if phase == "connect":
                raise failure
            return FakeWs()

        async def __aexit__(self, exc_type, exc, tb):
            return False

    with patch(
        "soniox_asr_python.websocket.websockets.connect",
        return_value=FakeConnectCM(),
    ):
        await client.connect()

    expected = [("exception", failure), ("close", 1000, "OK")]
    if phase == "receive":
        expected.insert(0, ("open",))
    assert events == expected
    ext.send_asr_error.assert_awaited_once()
    assert ext.send_asr_error.await_args.args[0].code == 1000


@pytest.mark.asyncio
@pytest.mark.parametrize("report_error_raises", [False, True])
async def test_1011_close_reconnects_even_if_exception_callback_fails(
    report_error_raises,
):
    ext = SonioxASRExtension("test")
    ext.ten_env = MagicMock()
    configure_mock_ten_env_for_asr_on_init(ext.ten_env)
    ext.on_disconnected = AsyncMock()
    ext._handle_reconnect = AsyncMock()
    ext.send_asr_error = AsyncMock(
        side_effect=(
            RuntimeError("error delivery failed")
            if report_error_raises
            else None
        )
    )
    failure = _connection_closed_error(1011, "internal server error")
    client = SonioxWebsocketClient("wss://example.invalid", "{}", "fake_key")
    client.on(SonioxWebsocketEvents.EXCEPTION, ext._handle_exception)
    client.on(SonioxWebsocketEvents.CLOSE, ext._handle_close)

    class FailedSocket:
        send = AsyncMock()

        async def recv(self):
            raise failure

    class Connection:
        async def __aenter__(self):
            return FailedSocket()

        async def __aexit__(self, *_args):
            return False

    with patch(
        "soniox_asr_python.websocket.websockets.connect",
        return_value=Connection(),
    ):
        await client.connect()

    # A later close notification must not start another reconnect.
    await client._call(SonioxWebsocketEvents.CLOSE, 1011, "late close")
    ext.send_asr_error.assert_awaited_once()
    ext.on_disconnected.assert_awaited_once()
    ext._handle_reconnect.assert_awaited_once()


@pytest.mark.asyncio
async def test_reconnect_runs_even_if_on_disconnected_fails():
    ext = SonioxASRExtension("test")
    ext.ten_env = MagicMock()
    configure_mock_ten_env_for_asr_on_init(ext.ten_env)
    ext.on_disconnected = AsyncMock(
        side_effect=RuntimeError("status report failed")
    )
    ext._handle_reconnect = AsyncMock()

    await ext._handle_close(1011, "internal server error")

    ext.on_disconnected.assert_awaited_once()
    ext._handle_reconnect.assert_awaited_once()


@pytest.mark.asyncio
async def test_stop_timeout_notifies_close_once():
    client = SonioxWebsocketClient("wss://example.invalid", "{}", "fake_key")
    exception = AsyncMock()
    close = AsyncMock()
    client.on(SonioxWebsocketEvents.EXCEPTION, exception)
    client.on(SonioxWebsocketEvents.CLOSE, close)

    async def timeout(awaitable, **_kwargs):
        awaitable.close()
        raise asyncio.TimeoutError

    with patch(
        "soniox_asr_python.websocket.asyncio.wait_for", side_effect=timeout
    ):
        await client.stop()

    await client._call(SonioxWebsocketEvents.CLOSE, 0, "late close")
    exception.assert_awaited_once()
    close.assert_awaited_once_with(0, "closed")
    assert client.state == client.State.STOPPED


@pytest.mark.asyncio
@pytest.mark.parametrize("state", ["STOPPING", "STOPPED"])
async def test_1011_after_stop_does_not_notify_discarded_client(state):
    client = SonioxWebsocketClient("wss://example.invalid", "{}", "fake_key")
    exception = AsyncMock()
    close = AsyncMock()
    client.on(SonioxWebsocketEvents.EXCEPTION, exception)
    client.on(SonioxWebsocketEvents.CLOSE, close)

    async def work(_ws):
        client.state = getattr(client.State, state)
        raise _connection_closed_error(1011, "late failure")

    class Connection:
        async def __aenter__(self):
            ws = MagicMock()
            ws.send = AsyncMock()
            return ws

        async def __aexit__(self, *_args):
            return False

    with (
        patch(
            "soniox_asr_python.websocket.websockets.connect",
            return_value=Connection(),
        ),
        patch.object(client, "_work", work),
    ):
        await client.connect()

    exception.assert_not_awaited()
    close.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("code", [1000, 1001])
async def test_connect_normal_close_emits_close_not_exception(code):
    """Actual connect()/recv path: ConnectionClosedOK emits CLOSE only."""
    client = SonioxWebsocketClient(
        "wss://example.invalid/ws",
        json.dumps({"model": "stt-rt-preview"}),
        "test-api-key",
    )
    events: list[tuple] = []
    normal = _connection_closed_ok(code, "OK")

    async def on_exception(e):
        events.append(("exception", e))

    async def on_open(_ts):
        events.append(("open",))

    async def on_close(code, message):
        events.append(("close", code, message))

    client.on(SonioxWebsocketEvents.EXCEPTION, on_exception)
    client.on(SonioxWebsocketEvents.OPEN, on_open)
    client.on(SonioxWebsocketEvents.CLOSE, on_close)

    class FakeWs:
        async def send(self, _message):
            return None

        async def recv(self):
            raise normal

    class FakeConnectCM:
        async def __aenter__(self):
            return FakeWs()

        async def __aexit__(self, exc_type, exc, tb):
            return False

    with patch(
        "soniox_asr_python.websocket.websockets.connect",
        return_value=FakeConnectCM(),
    ):
        await client.connect()

    assert events[0] == ("open",)
    assert "exception" not in [e[0] for e in events]
    assert events[-1] == ("close", code, "OK")


@pytest.mark.parametrize("code", [1000, 1001])
def test_normal_close_reconnect_does_not_send_error(patch_soniox_ws, code):
    from .conftest import create_fake_websocket_mocks, inject_websocket_mocks
    from ten_runtime import (
        AsyncExtensionTester,
        AsyncTenEnvTester,
        AudioFrame,
        Data,
        TenError,
        TenErrorCode,
    )
    from typing_extensions import override

    class NormalCloseTester(AsyncExtensionTester):
        def __init__(self):
            super().__init__()
            self.errors: list[dict] = []
            self.saw_disconnect = False
            self.sender_task: asyncio.Task[None] | None = None
            self.stopped = False

        async def audio_sender(self, ten_env: AsyncTenEnvTester):
            while not self.stopped:
                chunk = b"\x01\x02" * 160
                audio_frame = AudioFrame.create("pcm_frame")
                audio_frame.set_property_from_json(
                    "metadata", json.dumps({"session_id": "normal_close"})
                )
                audio_frame.alloc_buf(len(chunk))
                buf = audio_frame.lock_buf()
                buf[:] = chunk
                audio_frame.unlock_buf(buf)
                await ten_env.send_audio_frame(audio_frame)
                await asyncio.sleep(0.05)

        @override
        async def on_start(self, ten_env_tester: AsyncTenEnvTester) -> None:
            self.sender_task = asyncio.create_task(
                self.audio_sender(ten_env_tester)
            )

        @override
        async def on_data(
            self, ten_env_tester: AsyncTenEnvTester, data: Data
        ) -> None:
            name = data.get_name()
            payload = json.loads(data.get_property_to_json()[0])
            if name == "error":
                self.errors.append(payload)
            if (
                name == "connection_status_changed"
                and payload.get("current") == "disconnected"
            ):
                self.saw_disconnect = True
                self.stopped = True
                if self.sender_task:
                    self.sender_task.cancel()
                if self.errors:
                    ten_env_tester.stop_test(
                        TenError.create(
                            error_code=TenErrorCode.ErrorCodeGeneric,
                            error_message=(
                                f"unexpected error on normal close: {self.errors}"
                            ),
                        )
                    )
                else:
                    ten_env_tester.stop_test()

    tester = NormalCloseTester()

    async def custom_connect():
        await patch_soniox_ws.websocket_client.trigger_open()
        await asyncio.sleep(0.15)
        # Exercise the real classifier through the patched client class.
        await patch_soniox_ws.websocket_client.trigger_exception(
            _connection_closed_ok(code)
        )
        await patch_soniox_ws.websocket_client.trigger_close(code, "OK")

    mocks = create_fake_websocket_mocks(
        patch_soniox_ws, on_connect=custom_connect
    )
    inject_websocket_mocks(patch_soniox_ws, mocks)

    property_json = {
        "params": {
            "api_key": "fake_key",
            "url": "wss://fake.soniox.com/transcribe-websocket",
            "sample_rate": 16000,
            "dump": False,
            "dump_path": ".",
        }
    }
    tester.set_test_mode_single("soniox_asr_python", json.dumps(property_json))
    err = tester.run()
    assert err is None, f"normal close test failed: {err.error_message()}"
    assert tester.saw_disconnect


@pytest.mark.parametrize("code", [1000, 1001])
def test_abnormal_close_reports_non_fatal_error(patch_soniox_ws, code):
    from .conftest import create_fake_websocket_mocks, inject_websocket_mocks
    from ten_runtime import (
        AsyncExtensionTester,
        AsyncTenEnvTester,
        AudioFrame,
        Data,
        TenError,
        TenErrorCode,
    )
    from typing_extensions import override

    class GoingAwayTester(AsyncExtensionTester):
        def __init__(self):
            super().__init__()
            self.errors: list[dict] = []
            self.saw_disconnect = False
            self.sender_task: asyncio.Task[None] | None = None
            self.stopped = False

        async def audio_sender(self, ten_env: AsyncTenEnvTester):
            while not self.stopped:
                chunk = b"\x01\x02" * 160
                audio_frame = AudioFrame.create("pcm_frame")
                audio_frame.set_property_from_json(
                    "metadata", json.dumps({"session_id": "going_away"})
                )
                audio_frame.alloc_buf(len(chunk))
                buf = audio_frame.lock_buf()
                buf[:] = chunk
                audio_frame.unlock_buf(buf)
                await ten_env.send_audio_frame(audio_frame)
                await asyncio.sleep(0.05)

        @override
        async def on_start(self, ten_env_tester: AsyncTenEnvTester) -> None:
            self.sender_task = asyncio.create_task(
                self.audio_sender(ten_env_tester)
            )

        @override
        async def on_data(
            self, ten_env_tester: AsyncTenEnvTester, data: Data
        ) -> None:
            name = data.get_name()
            payload = json.loads(data.get_property_to_json()[0])
            if name == "error":
                self.errors.append(payload)
            if (
                name == "connection_status_changed"
                and payload.get("current") == "disconnected"
            ):
                self.saw_disconnect = True
                self.stopped = True
                if self.sender_task:
                    self.sender_task.cancel()
                if not self.errors:
                    ten_env_tester.stop_test(
                        TenError.create(
                            error_code=TenErrorCode.ErrorCodeGeneric,
                            error_message=(
                                "expected NON_FATAL error on abnormal close"
                            ),
                        )
                    )
                else:
                    ten_env_tester.stop_test()

    tester = GoingAwayTester()

    async def custom_connect():
        await patch_soniox_ws.websocket_client.trigger_open()
        await asyncio.sleep(0.15)
        await patch_soniox_ws.websocket_client.trigger_exception(
            _connection_closed_error(code, "incomplete handshake")
        )
        await patch_soniox_ws.websocket_client.trigger_close(
            code, "incomplete handshake"
        )

    mocks = create_fake_websocket_mocks(
        patch_soniox_ws, on_connect=custom_connect
    )
    inject_websocket_mocks(patch_soniox_ws, mocks)

    property_json = {
        "params": {
            "api_key": "fake_key",
            "url": "wss://fake.soniox.com/transcribe-websocket",
            "sample_rate": 16000,
            "dump": False,
            "dump_path": ".",
        }
    }
    tester.set_test_mode_single("soniox_asr_python", json.dumps(property_json))
    err = tester.run()
    assert err is None, f"going away test failed: {err.error_message()}"
    assert tester.saw_disconnect
    assert tester.errors, "expected ASR error for abnormal close"
    assert tester.errors[0]["code"] == 1000
