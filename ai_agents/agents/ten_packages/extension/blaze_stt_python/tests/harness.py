#
# This file is part of TEN Framework, an open source project.
# Licensed under the Apache License, Version 2.0.
# See the LICENSE file for more information.
#
"""Drive the extension through its TEN boundary against a local endpoint."""

import asyncio
import json
import time
from collections.abc import Awaitable, Callable
from typing import Any

from ten_runtime import (
    AsyncExtensionTester,
    AsyncTenEnvTester,
    AudioFrame,
    AudioFrameDataFmt,
    Data,
)

from .mock_server import MockBlazeSTT, available_port

KEY = "blz-test-key-0123456789abcdef"
ADDON = "blaze_stt_python"
SCENARIO_TIMEOUT_S = 5.0


class Session(AsyncExtensionTester):
    """Runs one scenario and records every data message the extension sends."""

    def __init__(self, scenario, server: MockBlazeSTT) -> None:
        super().__init__()
        self._scenario = scenario
        self.server = server
        self.env: AsyncTenEnvTester | None = None
        self.received: list[tuple[str, dict[str, Any]]] = []
        self._taken: set[int] = set()
        self._arrived = asyncio.Event()
        self.failure: BaseException | None = None

    async def on_start(self, ten_env_tester: AsyncTenEnvTester) -> None:
        self.env = ten_env_tester
        asyncio.create_task(self._run())

    async def _run(self) -> None:
        assert self.env is not None
        try:
            await asyncio.wait_for(
                self._scenario(self, self.server), SCENARIO_TIMEOUT_S
            )
        except BaseException as e:  # reported by run()
            self.failure = e
        finally:
            self.env.stop_test()

    async def on_data(
        self, ten_env_tester: AsyncTenEnvTester, data: Data
    ) -> None:
        raw, _ = data.get_property_to_json("")
        self.received.append((data.get_name(), json.loads(raw or "{}")))
        self._arrived.set()

    def _take(
        self, names: tuple[str, ...]
    ) -> tuple[str, dict[str, Any]] | None:
        for index, (name, payload) in enumerate(self.received):
            if index not in self._taken and name in names:
                self._taken.add(index)
                return name, payload
        return None

    async def expect(
        self, *names: str, timeout: float = 0.5
    ) -> tuple[str, dict[str, Any]]:
        """The oldest unread message with one of these names."""
        deadline = time.monotonic() + timeout
        while (found := self._take(names)) is None:
            remaining = deadline - time.monotonic()
            assert (
                remaining > 0
            ), f"no {names} within {timeout} s: {self.received}"
            self._arrived.clear()
            try:
                await asyncio.wait_for(self._arrived.wait(), remaining)
            except asyncio.TimeoutError:
                pass
        return found

    async def payload(self, name: str, timeout: float = 0.5) -> dict[str, Any]:
        return (await self.expect(name, timeout=timeout))[1]

    def unread(self, name: str) -> list[dict[str, Any]]:
        return [
            payload
            for index, (kind, payload) in enumerate(self.received)
            if kind == name and index not in self._taken
        ]

    async def assert_none(self, name: str, wait: float = 0.05) -> None:
        await asyncio.sleep(wait)
        assert not self.unread(name), self.unread(name)

    async def states(self, *expected: str, timeout: float = 0.5) -> None:
        for state in expected:
            change = await self.payload(
                "connection_status_changed", timeout=timeout
            )
            assert change["current"] == state, change

    async def connected(self) -> None:
        await self.states("connecting", "connected")

    async def hear(self, data: bytes, session: str | None = None) -> None:
        assert self.env is not None
        frame = AudioFrame.create("pcm_frame")
        if session is not None:
            frame.set_property_from_json(
                "metadata", json.dumps({"session_id": session})
            )
        frame.set_sample_rate(16000)
        frame.set_bytes_per_sample(2)
        frame.set_number_of_channels(1)
        frame.set_samples_per_channel(len(data) // 2)
        frame.set_data_fmt(AudioFrameDataFmt.INTERLEAVE)
        frame.alloc_buf(len(data))
        buf = frame.lock_buf()
        buf[:] = data
        frame.unlock_buf(buf)
        await self.env.send_audio_frame(frame)

    async def hear_ms(
        self, ms: int, value: int = 1, session: str | None = None
    ) -> bytes:
        """Send `ms` of audio as 10 ms frames; returns the bytes sent."""
        sent = b""
        for _ in range(ms // 10):
            frame = pcm(10, value)
            await self.hear(frame, session)
            sent += frame
        return sent

    async def send(self, name: str, **properties: Any) -> None:
        assert self.env is not None
        data = Data.create(name)
        for key, value in properties.items():
            if isinstance(value, dict):
                data.set_property_from_json(key, json.dumps(value))
            else:
                data.set_property_string(key, value)
        await self.env.send_data(data)


Scenario = Callable[[Session, MockBlazeSTT], Awaitable[None]]


def pcm(ms: int, value: int = 1) -> bytes:
    return bytes([value, 0]) * (16 * ms)


def props(params: dict[str, Any] | None = None, **top: Any) -> dict[str, Any]:
    return {
        "finalize_timeout_ms": 300,
        "reconnect_delay_ms": 10,
        **top,
        "params": {"api_key": KEY, **(params or {})},
    }


def case(
    properties: dict[str, Any],
    prepare: Callable[[MockBlazeSTT], None] | None = None,
):
    """Turn an async scenario into a test against a fresh local endpoint."""

    def decorator(scenario: Scenario):
        def test() -> None:
            with_url = json.loads(json.dumps(properties))
            server = MockBlazeSTT(available_port())
            with_url["params"].setdefault("url", server.url)
            if prepare is not None:
                prepare(server)
            server.start()
            try:
                session = Session(scenario, server)
                session.set_test_mode_single(ADDON, json.dumps(with_url))
                session.run()
            finally:
                server.stop()
            if session.failure is not None:
                raise session.failure

        test.__name__ = scenario.__name__
        test.__doc__ = scenario.__doc__
        return test

    return decorator
