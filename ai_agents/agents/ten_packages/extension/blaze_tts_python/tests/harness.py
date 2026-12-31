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
    Data,
)

from .mock_server import MockBlazeTTS, available_port

KEY = "blz-test-key-0123456789abcdef"
ADDON = "blaze_tts_python"
SCENARIO_TIMEOUT_S = 5.0
REQUEST_END, INTERRUPTED, ERROR = 1, 2, 3


class Session(AsyncExtensionTester):
    """Runs one scenario; records every data message and audio frame."""

    def __init__(self, scenario, server: MockBlazeTTS) -> None:
        super().__init__()
        self._scenario = scenario
        self.server = server
        self.env: AsyncTenEnvTester | None = None
        self.received: list[tuple[str, dict[str, Any]]] = []
        # (request from frame metadata, sample rate, bytes)
        self.frames: list[tuple[str, int, bytes]] = []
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

    async def on_audio_frame(
        self, ten_env_tester: AsyncTenEnvTester, audio_frame: AudioFrame
    ) -> None:
        raw, _ = audio_frame.get_property_to_json("metadata")
        metadata = json.loads(raw or "{}")
        buf = audio_frame.lock_buf()
        data = bytes(buf)
        audio_frame.unlock_buf(buf)
        self.frames.append(
            (
                str(metadata.get("request", "")),
                audio_frame.get_sample_rate(),
                data,
            )
        )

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

    def all(self, name: str) -> list[dict[str, Any]]:
        return [payload for kind, payload in self.received if kind == name]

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

    async def say(
        self,
        request_id: str,
        text: str,
        end: bool = False,
        metadata: dict[str, Any] | None = None,
    ) -> None:
        assert self.env is not None
        data = Data.create("tts_text_input")
        data.set_property_from_json(
            None,
            json.dumps(
                {
                    "request_id": request_id,
                    "text": text,
                    "text_input_end": end,
                    # The base copies request metadata onto each audio frame.
                    "metadata": metadata
                    or {"session_id": "s-1", "request": request_id},
                }
            ),
        )
        await self.env.send_data(data)

    async def flush(self, flush_id: str = "flush-1") -> None:
        assert self.env is not None
        data = Data.create("tts_flush")
        data.set_property_from_json(
            None, json.dumps({"flush_id": flush_id, "metadata": {}})
        )
        await self.env.send_data(data)

    async def audio_end(
        self, request_id: str, reason: int, timeout: float = 1.0
    ) -> dict[str, Any]:
        end = await self.payload("tts_audio_end", timeout=timeout)
        assert (end["request_id"], end["reason"]) == (request_id, reason), end
        return end

    def audio(self, request_id: str | None = None) -> bytes:
        return b"".join(
            data for rid, _, data in self.frames if request_id in (None, rid)
        )


Scenario = Callable[[Session, MockBlazeTTS], Awaitable[None]]


def props(params: dict[str, Any] | None = None, **top: Any) -> dict[str, Any]:
    return {
        "response_timeout_ms": 1000,
        "reconnect_delay_ms": 10,
        **top,
        "params": {"api_key": KEY, **(params or {})},
    }


def case(
    properties: dict[str, Any],
    prepare: Callable[[MockBlazeTTS], None] | None = None,
):
    """Turn an async scenario into a test against a fresh local endpoint."""

    def decorator(scenario: Scenario):
        def test() -> None:
            with_url = json.loads(json.dumps(properties))
            server = MockBlazeTTS(available_port())
            if with_url.get("url") == "MOCK":
                with_url["url"] = server.url  # the host-level endpoint
            else:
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
