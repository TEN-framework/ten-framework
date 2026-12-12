"""Serialize Spectrum controls and TTS input for a graph with scoped turns."""

import asyncio

from spatius import SpectrumSession


class SpectrumTurns:
    def __init__(self, session: SpectrumSession, emotions: tuple[str, ...]):
        self.session = session
        self.emotions = emotions
        self.lock = asyncio.Lock()
        self.latest = -1
        self.open = False
        self.started = False
        self.listening = False
        self.emotion: str | None = None

    async def prepare(self, turn: int) -> None:
        if turn <= self.latest:
            raise ValueError("turn_id must increase for each reply")
        await self.finish(self.latest, completed=False)
        self.latest = turn
        self.open = True
        self.started = False
        self.emotion = None

    def select(self, turn: int, emotion: str) -> None:
        if not self.open or self.latest != turn or self.started:
            raise ValueError("Reply cancelled, unknown, or already speaking")
        if emotion not in self.emotions:
            raise ValueError(f"Choose one of: {', '.join(self.emotions)}")
        self.emotion = emotion

    async def speech_start(self) -> None:
        if not self.listening:
            self.open = False
            await self.session.user_speak_start()
            self.listening = True

    async def speech_end(self) -> None:
        if self.listening:
            await self.session.user_speak_end()
            self.listening = False

    async def audio(self, turn: int, audio: bytes) -> None:
        if not self.open or self.latest != turn:
            return
        try:
            if not self.started:
                await self.speech_end()
                if self.emotion is not None:
                    await self.session.begin_reply(self.emotion)
                self.started = True
            await self.session.send_audio(audio, end=False)
        except Exception:
            self.open = False
            raise

    async def finish(self, turn: int, completed: bool) -> None:
        if self.open and self.latest == turn:
            self.open = False
            if self.started:
                if completed:
                    await self.session.send_audio(b"", end=True)
                else:
                    await self.session.interrupt()
