"""Prism speech handed on at playback speed, and how much was heard."""

import asyncio
import contextlib
import time
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from .config import OUTPUT_SAMPLE_RATE, SAMPLE_WIDTH

BYTES_PER_SECOND = OUTPUT_SAMPLE_RATE * SAMPLE_WIDTH
FRAME_SECONDS = 0.06
FRAME_BYTES = int(BYTES_PER_SECOND * FRAME_SECONDS)
# How far ahead of playback audio is handed on. What has been handed on cannot
# be called back, so this bounds what is wrongly counted as unheard.
LEAD_SECONDS = 0.4
# Prism sends about nine times faster than speech. This is far beyond any real
# reply, so passing it means playback has stopped.
MAX_QUEUED_SECONDS = 120


class PlaybackOverflowError(Exception):
    pass


@dataclass
class PlayedMessage:
    """One reply message: what was received, handed on, and heard."""

    item_id: str
    turn_id: int
    sent_bytes: int = 0
    received_bytes: int = 0
    # Anything handed on, played or not: what a flush has to clear.
    forwarded: bool = False
    end_at: float = 0.0
    generated: bool = False
    cancelled: bool = False
    played_out: bool = False

    def played_ms(self, now: float) -> int:
        seconds = self.sent_bytes / BYTES_PER_SECOND - max(
            0.0, self.end_at - now
        )
        return max(0, int(seconds * 1000))

    @property
    def finished(self) -> bool:
        return self.played_out or self.cancelled


class Playback:
    """Hands speech on at playback speed, and knows how much was heard.

    Nothing reports real playback to this extension, so it keeps one clock:
    audio plays back to back from when it is handed on. A message is
    played out when its last sample has played, not when it left the queue.
    """

    def __init__(
        self,
        send: Callable[[bytes], Awaitable[None]],
        on_played_out: Callable[[PlayedMessage], Awaitable[None]],
    ):
        self._send = send
        self._on_played_out = on_played_out
        self._queue: deque[tuple[PlayedMessage, bytes]] = deque()
        self._queued_bytes = 0
        self._wake = asyncio.Event()
        self._clock_end = 0.0
        self.messages: dict[str, PlayedMessage] = {}

    def start_message(self, item_id: str, turn_id: int) -> PlayedMessage:
        message = PlayedMessage(item_id, turn_id)
        self.messages[item_id] = message
        return message

    def add(self, item_id: str, pcm: bytes) -> None:
        message = self.messages.get(item_id)
        if message is None or message.finished or not pcm:
            return
        if (
            self._queued_bytes + len(pcm)
            > MAX_QUEUED_SECONDS * BYTES_PER_SECOND
        ):
            raise PlaybackOverflowError
        message.received_bytes += len(pcm)
        self._queue.append((message, pcm))
        self._queued_bytes += len(pcm)
        self._wake.set()

    def end_message(self, item_id: str) -> None:
        if message := self.messages.get(item_id):
            message.generated = True
            self._wake.set()

    def cancel(self, item_id: str) -> PlayedMessage | None:
        """Drop what has not played; the message keeps what was heard."""
        message = self.messages.get(item_id)
        if message is None or message.finished:
            return None
        now = time.monotonic()
        heard_ms = message.played_ms(now)
        message.cancelled = True
        if message.sent_bytes:
            # What was handed on is flushed, so nothing is playing any more.
            message.sent_bytes = heard_ms * BYTES_PER_SECOND // 1000
            message.end_at = now
            self._clock_end = min(self._clock_end, now)
        kept = [item for item in self._queue if item[0] is not message]
        self._queue = deque(kept)
        self._queued_bytes = sum(len(pcm) for _, pcm in kept)
        self._wake.set()
        return message

    def forget(self, item_id: str) -> None:
        message = self.messages.get(item_id)
        if message is not None and message.finished:
            del self.messages[item_id]

    def unfinished(self) -> list[PlayedMessage]:
        return [m for m in self.messages.values() if not m.finished]

    def reset(self) -> None:
        self._queue.clear()
        self._queued_bytes = 0
        self.messages.clear()
        self._clock_end = 0.0
        self._wake.set()

    def audible(self) -> bool:
        return bool(self._queue) or time.monotonic() < self._clock_end

    async def run(self) -> None:
        while True:
            await self._settle_played_out()
            if not self._queue:
                self._wake.clear()
                with contextlib.suppress(asyncio.TimeoutError):
                    await asyncio.wait_for(self._wake.wait(), self._next_end())
                continue
            wait = self._clock_end - time.monotonic() - LEAD_SECONDS
            if wait > 0:
                await asyncio.sleep(wait)
                continue
            await self._send_frame()

    async def _send_frame(self) -> None:
        message, pcm = self._queue.popleft()
        frame, rest = pcm[:FRAME_BYTES], pcm[FRAME_BYTES:]
        if rest:
            self._queue.appendleft((message, rest))
        self._queued_bytes -= len(frame)
        start = max(time.monotonic(), self._clock_end)
        self._clock_end = start + len(frame) / BYTES_PER_SECOND
        message.end_at = self._clock_end
        message.sent_bytes += len(frame)
        message.forwarded = True
        await self._send(frame)

    def _next_end(self) -> float | None:
        """Seconds until the next generated message plays its last sample."""
        ends = [m.end_at for m in self.messages.values() if self._waiting(m)]
        return max(0.0, min(ends) - time.monotonic()) if ends else None

    @staticmethod
    def _waiting(message: PlayedMessage) -> bool:
        return message.generated and not message.finished

    async def _settle_played_out(self) -> None:
        queued = {message.item_id for message, _ in self._queue}
        now = time.monotonic()
        for message in list(self.messages.values()):
            if not self._waiting(message) or message.item_id in queued:
                continue
            if now >= message.end_at:
                message.played_out = True
                await self._on_played_out(message)
