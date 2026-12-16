#
# This file is part of TEN Framework, an open source project.
# Licensed under the Apache License, Version 2.0.
# See the LICENSE file for more information.
#
"""Lifecycle, finalize and result-contract tests with a fake vendor client."""

import asyncio
import json
import os
import struct
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from ten_runtime import Data
from websockets.datastructures import Headers
from websockets.exceptions import (
    ConnectionClosedError,
    ConnectionClosedOK,
    InvalidStatus,
)
from websockets.frames import Close
from websockets.http11 import Response

from .. import extension as extension_module
from ..config import ShisaASRConfig
from ..extension import ShisaASRExtension
from ..websocket import SessionRejected

VOICED = struct.pack("<h", 8000) * 1600  # 100 ms, loud
QUIET = struct.pack("<h", 20) * 1600  # 100 ms of quiet room noise


class FakeClient:
    """Stand-in for ShisaASRClient; scripts connect outcomes per attempt."""

    script: list = []
    instances: list["FakeClient"] = []

    def __init__(self, **options):
        self.options = options
        self.on_message = options["on_message"]
        self.on_close = options["on_close"]
        self.connected = False
        self.sent: list[bytes] = []
        self.fail_send = False
        self.closed = False
        self._abort = asyncio.Event()
        FakeClient.instances.append(self)

    async def connect(self):
        outcome = FakeClient.script.pop(0) if FakeClient.script else "ok"
        if isinstance(outcome, BaseException):
            raise outcome
        if outcome == "stall":
            # Like the real client, close() aborts a pending handshake.
            await self._abort.wait()
            raise ConnectionError("handshake aborted")
        self.connected = True
        return {"type": "session.created", "session_id": "asr_sess_1"}

    async def send_audio(self, pcm: bytes):
        if self.fail_send:
            raise ConnectionError("send failed")
        self.sent.append(pcm)

    async def close(self, graceful: bool = True):
        self.closed = True
        self._abort.set()
        self.connected = False

    def user_audio(self) -> bytes:
        return b"".join(chunk for chunk in self.sent if chunk.strip(b"\x00"))

    def silence_ms(self) -> int:
        return sum(
            len(chunk) * 1000 // 32000
            for chunk in self.sent
            if not chunk.strip(b"\x00")
        )


@pytest.fixture(autouse=True)
def fake_client(monkeypatch):
    FakeClient.script = []
    FakeClient.instances = []
    monkeypatch.setattr(extension_module, "ShisaASRClient", FakeClient)
    yield


def make_extension(**params) -> tuple[ShisaASRExtension, MagicMock]:
    extension = ShisaASRExtension("shisa_asr_python")
    env = MagicMock()
    env.send_data = AsyncMock()
    extension.ten_env = env
    config = ShisaASRConfig(
        params={
            "api_key": "shsk:secret",
            "language": "en",
            "finalize_timeout_ms": 1500,
            "finalize_grace_ms": 300,
            **params,
        }
    )
    config.update(config.params)
    config.validate_config()
    extension.config = config
    extension.metadata = {"session_id": "s1"}
    extension.session_id = "s1"
    extension.reconnect_base_delay = 0.01
    extension.reconnect_max_delay = 0.05
    return extension, env


def outputs(env, name):
    return [
        json.loads(call.args[0].get_property_to_json("")[0])
        for call in env.send_data.call_args_list
        if call.args[0].get_name() == name
    ]


def names(env):
    return [call.args[0].get_name() for call in env.send_data.call_args_list]


def frame(data: bytes, session_id: str = "s1"):
    return SimpleNamespace(
        get_buf=lambda: data,
        get_property_to_json=lambda _key: (
            json.dumps({"session_id": session_id}),
            None,
        ),
    )


def finalize_data(finalize_id: str, session_id: str = "s1") -> Data:
    data = Data.create("asr_finalize")
    data.set_property_from_json(
        None,
        json.dumps(
            {"finalize_id": finalize_id, "metadata": {"session_id": session_id}}
        ),
    )
    return data


async def connect(extension):
    await extension.start_connection()
    assert extension.is_connected()
    return FakeClient.instances[-1]


async def vendor(client, kind, **fields):
    await client.on_message({"type": kind, **fields})


def invalid_status(status: int, code: str) -> InvalidStatus:
    body = json.dumps({"error": {"code": code, "message": "denied"}}).encode()
    return InvalidStatus(Response(status, "Rejected", Headers(), body))


# ---------------------------------------------------------------- connection


def test_connection_status_reports_connected_after_session_created():
    async def run():
        extension, env = make_extension()
        await connect(extension)
        return env

    env = asyncio.run(run())
    statuses = outputs(env, "connection_status_changed")
    assert [s["current"] for s in statuses] == ["connecting", "connected"]
    assert "shsk:secret" not in json.dumps(statuses)
    vendor_metadata = statuses[-1]["metadata"]["vendor_metadata"]
    assert vendor_metadata["url"] == "wss://api.shisa.ai/ws/asr/realtime"
    assert vendor_metadata["language"] == "en"
    metrics = outputs(env, "metrics")
    assert any("connect_delay" in m["metrics"] for m in metrics)


def test_vendor_metadata_is_empty_before_config():
    extension = ShisaASRExtension("shisa_asr_python")
    assert extension.vendor_metadata() == {}


@pytest.mark.parametrize(
    "status,code",
    [
        (401, "invalid_token"),
        (403, "invalid_token"),
        (402, "insufficient_balance"),
        (403, "model_not_in_plan"),
        # Funding exhaustion is a 429 but must not be retried.
        (429, "free_allowance_exhausted"),
    ],
)
def test_auth_rejection_is_fatal_and_never_retried(status, code):
    async def run():
        extension, env = make_extension()
        FakeClient.script = [invalid_status(status, code)]
        await extension.start_connection()
        await asyncio.sleep(0.1)
        return extension, env

    extension, env = asyncio.run(run())
    errors = outputs(env, "error")
    assert len(errors) == 1
    assert errors[0]["code"] == -1000
    assert errors[0]["vendor_info"]["code"] == code
    assert errors[0]["vendor_info"]["vendor"] == "shisa"
    assert len(FakeClient.instances) == 1
    assert extension._reconnect_task is None
    statuses = outputs(env, "connection_status_changed")
    assert [s["current"] for s in statuses] == ["connecting", "disconnected"]


def test_config_rejection_at_handshake_is_fatal():
    async def run():
        extension, env = make_extension()
        FakeClient.script = [
            SessionRejected(
                {"type": "error", "code": "invalid_config", "fatal": True}
            )
        ]
        await extension.start_connection()
        await asyncio.sleep(0.05)
        return extension, env

    extension, env = asyncio.run(run())
    assert outputs(env, "error")[0]["code"] == -1000
    assert extension._session_fatal
    assert len(FakeClient.instances) == 1


def test_transient_failures_retry_without_fatal_until_ready():
    async def run():
        extension, env = make_extension()
        FakeClient.script = [
            OSError("dns"),
            invalid_status(503, "backends_at_capacity"),
            invalid_status(429, "rate_limited"),
            "ok",
        ]
        await extension.start_connection()
        for _ in range(100):
            if extension.is_connected():
                break
            await asyncio.sleep(0.02)
        return extension, env

    extension, env = asyncio.run(run())
    assert extension.is_connected()
    errors = outputs(env, "error")
    assert len(errors) == 3
    assert {e["code"] for e in errors} == {1000}
    assert len(FakeClient.instances) == 4


def test_abnormal_close_reports_error_once_and_reconnects():
    async def run():
        extension, env = make_extension()
        client = await connect(extension)
        error = ConnectionClosedError(Close(1011, "boom"), None)
        client.connected = False  # the real client clears it before on_close
        await client.on_close(1011, "boom", error)
        # A second close callback for the same failure is ignored.
        await client.on_close(1011, "boom", error)
        for _ in range(100):
            if extension.is_connected() and len(FakeClient.instances) == 2:
                break
            await asyncio.sleep(0.02)
        return extension, env

    extension, env = asyncio.run(run())
    errors = outputs(env, "error")
    assert len(errors) == 1 and errors[0]["code"] == 1000
    assert errors[0]["vendor_info"]["code"] == "1011"
    assert extension.is_connected()
    currents = [s["current"] for s in outputs(env, "connection_status_changed")]
    assert currents == [
        "connecting",
        "connected",
        "disconnected",
        "connecting",
        "connected",
    ]


def test_normal_close_sends_no_error_but_reconnects():
    async def run():
        extension, env = make_extension()
        client = await connect(extension)
        client.connected = False
        await client.on_close(
            1000, "bye", ConnectionClosedOK(Close(1000, ""), None)
        )
        for _ in range(100):
            if len(FakeClient.instances) == 2 and extension.is_connected():
                break
            await asyncio.sleep(0.02)
        return extension, env

    extension, env = asyncio.run(run())
    assert not outputs(env, "error")
    assert extension.is_connected()


def test_stale_callbacks_cannot_touch_the_replacement_connection():
    async def run():
        extension, env = make_extension()
        old = await connect(extension)
        await extension.stop_connection()
        new = await connect(extension)
        await vendor(old, "asr.final_result", utterance_id="u", text="stale")
        await old.on_close(1011, "late", None)
        await asyncio.sleep(0.05)
        return extension, env, new

    extension, env, new = asyncio.run(run())
    assert not outputs(env, "asr_result")
    assert not outputs(env, "error")
    assert extension.client is new and extension.is_connected()


def test_no_reconnect_after_stop():
    async def run():
        extension, env = make_extension()
        client = await connect(extension)
        extension.stopped = True
        await extension.stop_connection()
        await client.on_close(1011, "late", None)
        await asyncio.sleep(0.05)
        return extension

    extension = asyncio.run(run())
    assert extension._reconnect_task is None
    assert len(FakeClient.instances) == 1


def test_stop_during_stalled_handshake_returns_promptly():
    async def run():
        extension, env = make_extension()
        FakeClient.script = ["stall"]
        task = asyncio.create_task(extension.start_connection())
        await asyncio.sleep(0.05)
        extension.stopped = True
        await asyncio.wait_for(extension.stop_connection(), 1.0)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        return env

    env = asyncio.run(run())
    assert not outputs(env, "error")


def test_invalid_params_emit_one_fatal_error_and_never_connect():
    async def run():
        extension = ShisaASRExtension("shisa_asr_python")
        env = MagicMock()
        env.send_data = AsyncMock()
        env.get_property_bool = AsyncMock(return_value=(True, None))
        env.get_property_to_json = AsyncMock(
            return_value=(json.dumps({"params": {"api_key": ""}}), None)
        )
        await extension.on_init(env)
        await extension.start_connection()
        await extension._ensure_connection()
        extension.stopped = True
        return extension, env

    extension, env = asyncio.run(run())
    errors = outputs(env, "error")
    assert len(errors) == 1 and errors[0]["code"] == -1000
    assert "api_key" in errors[0]["message"]
    assert not FakeClient.instances
    assert extension.auto_connect is False


def test_vendor_errors_separate_severity_and_vendor_info():
    async def run():
        extension, env = make_extension()
        client = await connect(extension)
        await vendor(
            client,
            "error",
            code="finalization_failed",
            message="Finalization failed",
            fatal=False,
            utterance_id="u1",
        )
        await vendor(
            client,
            "error",
            code="invalid_config",
            message="bad",
            fatal=True,
        )
        return extension, env

    extension, env = asyncio.run(run())
    errors = outputs(env, "error")
    assert [e["code"] for e in errors] == [1000, -1000]
    assert errors[0]["vendor_info"] == {
        "vendor": "shisa",
        "code": "finalization_failed",
        "message": "Finalization failed",
    }
    assert extension._session_fatal


def test_plan_error_in_session_is_fatal_and_stops_reconnect():
    async def run():
        extension, env = make_extension()
        client = await connect(extension)
        # Router-owned codes nest the code; the flat one may be generic.
        await vendor(
            client,
            "error",
            code="error",
            error={"code": "model_not_in_plan", "type": "model_not_in_plan"},
            message="not in plan",
        )
        client.connected = False
        await client.on_close(1008, "policy", None)
        await asyncio.sleep(0.1)
        return extension, env

    extension, env = asyncio.run(run())
    errors = outputs(env, "error")
    assert errors[0]["code"] == -1000
    assert errors[0]["vendor_info"]["code"] == "model_not_in_plan"
    assert extension._session_fatal
    assert extension._reconnect_task is None
    assert len(FakeClient.instances) == 1


# ------------------------------------------------------------------- results


def test_results_have_contract_shape_and_language():
    async def run():
        extension, env = make_extension()
        client = await connect(extension)
        await extension._handle_audio_frame(env, frame(VOICED * 3))
        await vendor(
            client,
            "asr.partial_result",
            utterance_id="u1",
            result_id="u1:p1",
            text="hello",
            audio_start_ms=0,
            audio_end_ms=200,
        )
        await vendor(
            client,
            "asr.partial_result",
            utterance_id="u1",
            text="",
            audio_start_ms=0,
            audio_end_ms=250,
        )
        await vendor(
            client,
            "asr.final_result",
            utterance_id="u1",
            result_id="u1:final",
            text="hello world",
            language="en",
            audio_start_ms=0,
            audio_end_ms=300,
            session_id="asr_sess_1",
        )
        await vendor(
            client,
            "asr.final_result",
            utterance_id="u2",
            text="",
            audio_start_ms=0,
            audio_end_ms=0,
        )
        return env

    env = asyncio.run(run())
    results = outputs(env, "asr_result")
    assert [(r["text"], r["final"]) for r in results] == [
        ("hello", False),
        ("hello world", True),
    ]
    final = results[1]
    assert final["language"] == "en-US"
    assert final["start_ms"] == 0 and final["duration_ms"] == 300
    assert final["metadata"]["session_id"] == "s1"
    assert "session_id" not in {k for k in final if k != "metadata"}
    info = final["metadata"]["asr_info"]
    assert info["vendor"] == "shisa"
    assert info["utterance_id"] == "u1"
    assert info["result_id"] == "u1:final"
    assert results[0]["id"] == results[1]["id"]


def test_late_result_keeps_the_session_that_produced_the_audio():
    async def run():
        extension, env = make_extension()
        client = await connect(extension)
        await extension._handle_audio_frame(env, frame(VOICED * 5, "A"))
        await extension._handle_audio_frame(env, frame(VOICED * 5, "B"))
        await vendor(
            client,
            "asr.final_result",
            utterance_id="a",
            text="from a",
            audio_start_ms=100,
            audio_end_ms=400,
        )
        await vendor(
            client,
            "asr.final_result",
            utterance_id="b",
            text="from b",
            audio_start_ms=600,
            audio_end_ms=900,
        )
        return extension, env

    extension, env = asyncio.run(run())
    results = outputs(env, "asr_result")
    assert [r["metadata"]["session_id"] for r in results] == ["A", "B"]
    assert extension.metadata["session_id"] == "B"


def test_timestamps_exclude_injected_silence_and_continue_across_connections():
    async def run():
        extension, env = make_extension(finalize_grace_ms=0)
        client = await connect(extension)
        await extension._handle_audio_frame(env, frame(VOICED * 10))  # 1 s
        await vendor(
            client, "speech_started", utterance_id="u1", audio_start_ms=0
        )
        task = asyncio.create_task(extension.on_data(env, finalize_data("f1")))
        await asyncio.sleep(0.35)  # ~300 ms of silence injected
        await vendor(
            client,
            "speech_stopped",
            utterance_id="u1",
            audio_start_ms=0,
            audio_end_ms=1000,
        )
        await vendor(
            client,
            "asr.final_result",
            utterance_id="u1",
            text="one",
            audio_start_ms=0,
            audio_end_ms=1000,
        )
        await task
        assert client.silence_ms() >= 200
        # Speech after the silence: vendor clock includes the silence.
        silence = client.silence_ms()
        await extension._handle_audio_frame(env, frame(VOICED * 5))
        await vendor(
            client,
            "asr.final_result",
            utterance_id="u2",
            text="two",
            audio_start_ms=1000 + silence,
            audio_end_ms=1500 + silence,
        )
        # A new connection restarts the vendor clock at zero.
        await extension.stop_connection()
        second = await connect(extension)
        await extension._handle_audio_frame(env, frame(VOICED * 2))
        await vendor(
            second,
            "asr.final_result",
            utterance_id="v1",
            text="three",
            audio_start_ms=0,
            audio_end_ms=200,
        )
        return env

    env = asyncio.run(run())
    results = [r for r in outputs(env, "asr_result") if r["final"]]
    assert [(r["text"], r["start_ms"], r["duration_ms"]) for r in results] == [
        ("one", 0, 1000),
        ("two", 1000, 500),
        ("three", 1500, 200),
    ]


# ------------------------------------------------------------------ finalize


def test_finalize_waits_for_the_final_and_echoes_its_request():
    async def run():
        extension, env = make_extension()
        client = await connect(extension)
        await extension._handle_audio_frame(env, frame(VOICED * 5))
        await vendor(
            client, "speech_started", utterance_id="u1", audio_start_ms=0
        )
        task = asyncio.create_task(
            extension.on_data(env, finalize_data("f1", "s1"))
        )
        await asyncio.sleep(0.05)
        # A frame from another session must not relabel the echo.
        await extension._handle_audio_frame(env, frame(QUIET, "other"))
        assert not task.done()
        await vendor(
            client,
            "speech_stopped",
            utterance_id="u1",
            audio_start_ms=0,
            audio_end_ms=500,
        )
        assert not task.done()
        await vendor(
            client,
            "asr.final_result",
            utterance_id="u1",
            text="done",
            audio_start_ms=0,
            audio_end_ms=500,
        )
        await asyncio.wait_for(task, 1)
        return env

    env = asyncio.run(run())
    order = [n for n in names(env) if n in ("asr_result", "asr_finalize_end")]
    assert order == ["asr_result", "asr_finalize_end"]
    end = outputs(env, "asr_finalize_end")
    assert end == [{"finalize_id": "f1", "metadata": {"session_id": "s1"}}]
    metrics = [m["metrics"] for m in outputs(env, "metrics")]
    assert any("ttlw" in m for m in metrics)


def test_same_session_completes_two_audio_finalize_cycles():
    async def turn(extension, env, client, index):
        utterance = f"u{index}"
        start = (index - 1) * 1000
        await extension._handle_audio_frame(env, frame(VOICED * 5))
        await vendor(
            client,
            "speech_started",
            utterance_id=utterance,
            audio_start_ms=start,
        )
        task = asyncio.create_task(
            extension.on_data(env, finalize_data(f"f{index}", "s1"))
        )
        await asyncio.sleep(0.05)
        # The second finalize must wait for its own final, not reuse the
        # first turn's completion.
        assert not task.done()
        for kind in ("speech_stopped", "asr.final_result"):
            await vendor(
                client,
                kind,
                utterance_id=utterance,
                text=f"turn {index}",
                audio_start_ms=start,
                audio_end_ms=start + 500,
            )
        await asyncio.wait_for(task, 1)

    async def run():
        extension, env = make_extension()
        client = await connect(extension)
        await turn(extension, env, client, 1)
        await turn(extension, env, client, 2)
        return env

    env = asyncio.run(run())
    finals = [r["text"] for r in outputs(env, "asr_result") if r["final"]]
    assert finals == ["turn 1", "turn 2"]
    ends = outputs(env, "asr_finalize_end")
    assert [e["finalize_id"] for e in ends] == ["f1", "f2"]
    assert all(e["metadata"] == {"session_id": "s1"} for e in ends)
    order = [n for n in names(env) if n in ("asr_result", "asr_finalize_end")]
    assert order == [
        "asr_result",
        "asr_finalize_end",
        "asr_result",
        "asr_finalize_end",
    ]
    assert len(FakeClient.instances) == 1


def test_finalize_after_trailing_silence_returns_without_waiting():
    async def run():
        extension, env = make_extension()
        client = await connect(extension)
        await extension._handle_audio_frame(env, frame(VOICED * 3))
        await vendor(
            client, "speech_started", utterance_id="u1", audio_start_ms=0
        )
        await vendor(
            client,
            "speech_stopped",
            utterance_id="u1",
            audio_start_ms=0,
            audio_end_ms=300,
        )
        await vendor(
            client,
            "asr.final_result",
            utterance_id="u1",
            text="hi",
            audio_start_ms=0,
            audio_end_ms=300,
        )
        await extension._handle_audio_frame(env, frame(QUIET * 5))
        loop = asyncio.get_running_loop()
        start = loop.time()
        await extension.on_data(env, finalize_data("f1"))
        return loop.time() - start, client, env

    elapsed, client, env = asyncio.run(run())
    assert elapsed < 0.05
    assert client.silence_ms() == 0
    assert len(outputs(env, "asr_finalize_end")) == 1


def test_finalize_on_a_silent_stream_needs_no_vendor_result():
    async def run():
        extension, env = make_extension()
        client = await connect(extension)
        await extension._handle_audio_frame(env, frame(QUIET * 3))
        await extension.on_data(env, finalize_data("f1"))
        return client, env

    client, env = asyncio.run(run())
    assert outputs(env, "asr_finalize_end")[0]["finalize_id"] == "f1"
    assert client.silence_ms() == 0


def test_disconnected_finalize_acknowledges_and_discards_buffered_audio():
    async def run():
        extension, env = make_extension()
        await extension._handle_audio_frame(env, frame(VOICED, "s1"))
        assert extension.buffered_frames.qsize() == 1
        await extension.on_data(env, finalize_data("f1", "s1"))
        await connect(extension)
        return extension, env

    extension, env = asyncio.run(run())
    assert outputs(env, "asr_finalize_end") == [
        {"finalize_id": "f1", "metadata": {"session_id": "s1"}}
    ]
    assert FakeClient.instances[-1].sent == []


def test_finalize_timeout_still_acknowledges_and_feeds_silence():
    async def run():
        extension, env = make_extension(finalize_timeout_ms=1000)
        client = await connect(extension)
        await extension._handle_audio_frame(env, frame(VOICED * 3))
        await vendor(
            client, "speech_started", utterance_id="u1", audio_start_ms=0
        )
        loop = asyncio.get_running_loop()
        start = loop.time()
        await extension.on_data(env, finalize_data("f1"))
        return loop.time() - start, client, env

    elapsed, client, env = asyncio.run(run())
    assert 0.9 <= elapsed < 1.6
    assert client.silence_ms() >= 600
    assert len(outputs(env, "asr_finalize_end")) == 1


def test_finalize_feeds_no_silence_while_live_audio_flows():
    async def run():
        extension, env = make_extension(finalize_timeout_ms=1000)
        client = await connect(extension)
        await extension._handle_audio_frame(env, frame(VOICED))
        await vendor(
            client, "speech_started", utterance_id="u1", audio_start_ms=0
        )
        task = asyncio.create_task(extension.on_data(env, finalize_data("f1")))
        for _ in range(8):
            await extension._handle_audio_frame(env, frame(QUIET))
            await asyncio.sleep(0.05)
        await vendor(
            client,
            "speech_stopped",
            utterance_id="u1",
            audio_start_ms=0,
            audio_end_ms=100,
        )
        await vendor(
            client,
            "asr.final_result",
            utterance_id="u1",
            text="x",
            audio_start_ms=0,
            audio_end_ms=100,
        )
        await task
        return client

    client = asyncio.run(run())
    assert client.silence_ms() == 0


def test_late_final_for_an_earlier_utterance_does_not_release_finalize():
    async def run():
        extension, env = make_extension()
        client = await connect(extension)
        await extension._handle_audio_frame(env, frame(VOICED * 10))
        await vendor(
            client, "speech_started", utterance_id="u1", audio_start_ms=0
        )
        await vendor(
            client,
            "speech_stopped",
            utterance_id="u1",
            audio_start_ms=0,
            audio_end_ms=400,
        )
        await vendor(
            client, "speech_started", utterance_id="u2", audio_start_ms=600
        )
        task = asyncio.create_task(extension.on_data(env, finalize_data("f1")))
        await asyncio.sleep(0.05)
        await vendor(
            client,
            "asr.final_result",
            utterance_id="u1",
            text="first",
            audio_start_ms=0,
            audio_end_ms=400,
        )
        await asyncio.sleep(0.05)
        released_early = task.done()
        await vendor(
            client,
            "speech_stopped",
            utterance_id="u2",
            audio_start_ms=600,
            audio_end_ms=1000,
        )
        await vendor(
            client,
            "asr.final_result",
            utterance_id="u2",
            text="second",
            audio_start_ms=600,
            audio_end_ms=1000,
        )
        await asyncio.wait_for(task, 1)
        return released_early, env

    released_early, env = asyncio.run(run())
    assert not released_early
    order = [
        (n, p.get("text"))
        for n, p in (
            (
                c.args[0].get_name(),
                json.loads(c.args[0].get_property_to_json("")[0]),
            )
            for c in env.send_data.call_args_list
        )
        if n in ("asr_result", "asr_finalize_end")
    ]
    assert order == [
        ("asr_result", "first"),
        ("asr_result", "second"),
        ("asr_finalize_end", None),
    ]


def test_short_speech_after_a_final_is_pending_until_reported():
    async def run():
        extension, env = make_extension(finalize_grace_ms=300)
        client = await connect(extension)
        await extension._handle_audio_frame(env, frame(VOICED * 3))
        await vendor(
            client, "speech_started", utterance_id="u1", audio_start_ms=0
        )
        await vendor(
            client,
            "speech_stopped",
            utterance_id="u1",
            audio_start_ms=0,
            audio_end_ms=300,
        )
        await vendor(
            client,
            "asr.final_result",
            utterance_id="u1",
            text="first",
            audio_start_ms=0,
            audio_end_ms=300,
        )
        # A short new word the server has not reported yet.
        await extension._handle_audio_frame(env, frame(VOICED))
        task = asyncio.create_task(extension.on_data(env, finalize_data("f1")))
        await asyncio.sleep(0.1)
        assert not task.done()
        await vendor(
            client, "speech_started", utterance_id="u2", audio_start_ms=300
        )
        await asyncio.sleep(0.4)  # beyond the grace window
        still_waiting = not task.done()
        await vendor(
            client,
            "speech_stopped",
            utterance_id="u2",
            audio_start_ms=300,
            audio_end_ms=400,
        )
        await vendor(
            client,
            "asr.final_result",
            utterance_id="u2",
            text="yes",
            audio_start_ms=300,
            audio_end_ms=400,
        )
        await asyncio.wait_for(task, 1)
        return still_waiting, env

    still_waiting, env = asyncio.run(run())
    assert still_waiting
    texts = [r["text"] for r in outputs(env, "asr_result")]
    assert texts == ["first", "yes"]
    assert names(env)[-1] == "asr_finalize_end"


def test_unreported_noise_releases_finalize_after_the_grace_window():
    async def run():
        extension, env = make_extension(finalize_grace_ms=300)
        client = await connect(extension)
        await extension._handle_audio_frame(env, frame(VOICED))
        loop = asyncio.get_running_loop()
        start = loop.time()
        await extension.on_data(env, finalize_data("f1"))
        return loop.time() - start, client

    elapsed, client = asyncio.run(run())
    assert 0.25 <= elapsed < 0.8
    assert client.silence_ms() >= 200


def test_continuation_final_keeps_the_utterance_open():
    async def run():
        extension, env = make_extension()
        client = await connect(extension)
        await extension._handle_audio_frame(env, frame(VOICED * 10))
        await vendor(
            client, "speech_started", utterance_id="u1", audio_start_ms=0
        )
        await vendor(
            client,
            "speech_stopped",
            utterance_id="u1",
            audio_start_ms=0,
            audio_end_ms=1000,
        )
        task = asyncio.create_task(extension.on_data(env, finalize_data("f1")))
        await vendor(
            client,
            "asr.final_result",
            utterance_id="u1",
            text="part one",
            audio_start_ms=0,
            audio_end_ms=500,
            continuation_of="u1:prev",
        )
        await asyncio.sleep(0.05)
        open_after_part = not task.done()
        await vendor(
            client,
            "asr.final_result",
            utterance_id="u1",
            text="part two",
            audio_start_ms=500,
            audio_end_ms=1000,
            continuation_of="u1:final1",
        )
        await asyncio.wait_for(task, 1)
        return open_after_part

    assert asyncio.run(run())


def test_concurrent_finalizes_echo_their_own_ids_and_sessions():
    async def run():
        extension, env = make_extension()
        client = await connect(extension)
        await extension._handle_audio_frame(env, frame(VOICED * 3))
        await vendor(
            client, "speech_started", utterance_id="u1", audio_start_ms=0
        )
        first = asyncio.create_task(
            extension.on_data(env, finalize_data("f1", "A"))
        )
        await asyncio.sleep(0.02)
        second = asyncio.create_task(
            extension.on_data(env, finalize_data("f2", "B"))
        )
        await asyncio.sleep(0.02)
        await vendor(
            client,
            "speech_stopped",
            utterance_id="u1",
            audio_start_ms=0,
            audio_end_ms=300,
        )
        await vendor(
            client,
            "asr.final_result",
            utterance_id="u1",
            text="x",
            audio_start_ms=0,
            audio_end_ms=300,
        )
        await asyncio.wait_for(asyncio.gather(first, second), 2)
        return env

    env = asyncio.run(run())
    assert outputs(env, "asr_finalize_end") == [
        {"finalize_id": "f1", "metadata": {"session_id": "A"}},
        {"finalize_id": "f2", "metadata": {"session_id": "B"}},
    ]


def test_connection_loss_during_finalize_acknowledges_promptly():
    async def run():
        extension, env = make_extension()
        client = await connect(extension)
        await extension._handle_audio_frame(env, frame(VOICED * 3))
        await vendor(
            client, "speech_started", utterance_id="u1", audio_start_ms=0
        )
        task = asyncio.create_task(extension.on_data(env, finalize_data("f1")))
        await asyncio.sleep(0.05)
        client.connected = False
        await client.on_close(1011, "gone", None)
        await asyncio.wait_for(task, 0.5)
        return env

    env = asyncio.run(run())
    assert len(outputs(env, "asr_finalize_end")) == 1


# ------------------------------------------------------------- buffering/dump


def test_buffered_audio_drains_in_order_after_connect():
    async def run():
        extension, env = make_extension()
        frames = [struct.pack("<h", 5000 + i) * 160 for i in range(3)]
        for data in frames:
            await extension._handle_audio_frame(env, frame(data))
        client = await connect(extension)
        return frames, client

    frames, client = asyncio.run(run())
    assert client.sent == frames


def test_buffered_audio_from_an_older_session_is_dropped():
    async def run():
        extension, env = make_extension()
        await extension._handle_audio_frame(env, frame(VOICED, "old"))
        await extension._handle_audio_frame(env, frame(QUIET + VOICED, "new"))
        client = await connect(extension)
        return client

    client = asyncio.run(run())
    assert client.sent == [QUIET + VOICED]


def test_failed_send_keeps_frames_and_marks_the_link_unusable():
    async def run():
        extension, env = make_extension()
        client = await connect(extension)
        client.fail_send = True
        await extension._handle_audio_frame(env, frame(VOICED))
        assert not extension.is_connected()
        assert extension.buffered_frames.qsize() == 1
        assert extension.audio_timeline.get_total_user_audio_duration() == 0
        # The close handler is held until it finishes, then released.
        assert len(extension._background_tasks) == 1
        await asyncio.sleep(0.2)
        assert not extension._background_tasks
        return extension

    extension = asyncio.run(run())
    assert extension.is_connected()
    assert FakeClient.instances[-1].sent == [VOICED]


def test_dump_contains_only_user_audio(tmp_path):
    async def run():
        extension, env = make_extension(finalize_timeout_ms=1000)
        extension.config.dump = True
        extension.audio_dumper = extension_module.Dumper(
            os.path.join(tmp_path, "shisa_asr_in.pcm")
        )
        await extension.audio_dumper.start()
        client = await connect(extension)
        await extension._handle_audio_frame(env, frame(VOICED * 2))
        await vendor(
            client, "speech_started", utterance_id="u1", audio_start_ms=0
        )
        await extension.on_data(env, finalize_data("f1"))
        await extension._stop_audio_dumper()
        return client

    client = asyncio.run(run())
    assert client.silence_ms() > 0
    with open(os.path.join(tmp_path, "shisa_asr_in.pcm"), "rb") as dump:
        assert dump.read() == VOICED * 2
