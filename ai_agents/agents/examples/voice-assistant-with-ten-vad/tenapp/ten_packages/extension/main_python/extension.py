import asyncio
import json
import time
from typing import Literal

from .agent.decorators import agent_event_handler
from ten_runtime import (
    AsyncExtension,
    AsyncTenEnv,
    Cmd,
    Data,
    StatusCode,
)

from .agent.agent import Agent
from .agent.events import (
    ASRResultEvent,
    LLMResponseEvent,
    ToolRegisterEvent,
    UserJoinedEvent,
    UserLeftEvent,
    VadStartOfSentenceEvent,
    VadEndOfSentenceEvent,
)
from .helper import _send_cmd, _send_data, parse_sentences
from .config import MainControlConfig  # assume extracted from your base model

import uuid


class MainControlExtension(AsyncExtension):
    """
    The entry point of the agent module.
    Consumes semantic AgentEvents from the Agent class and drives the runtime behavior.
    """

    def __init__(self, name: str):
        super().__init__(name)
        self.ten_env: AsyncTenEnv = None
        self.agent: Agent = None
        self.config: MainControlConfig = None

        self.stopped: bool = False
        self._rtc_user_count: int = 0
        self.sentence_fragment: str = ""
        self.turn_id: int = 0
        self.session_id: str = "0"
        self._turn_lock = asyncio.Lock()

    def _current_metadata(self) -> dict:
        return {"session_id": self.session_id, "turn_id": self.turn_id}

    async def on_init(self, ten_env: AsyncTenEnv):
        self.ten_env = ten_env

        # Load config from runtime properties
        config_json, _ = await ten_env.get_property_to_json(None)
        self.config = MainControlConfig.model_validate_json(config_json)

        self.agent = Agent(ten_env)

        # Now auto-register decorated methods
        for attr_name in dir(self):
            fn = getattr(self, attr_name)
            event_type = getattr(fn, "_agent_event_type", None)
            if event_type:
                self.agent.on(event_type, fn)

    # === Register handlers with decorators ===
    @agent_event_handler(UserJoinedEvent)
    async def _on_user_joined(self, event: UserJoinedEvent):
        self._rtc_user_count += 1
        if self._rtc_user_count == 1 and self.config and self.config.greeting:
            if self.config.spectrum_avatar:
                turn = await self._prepare_spectrum_reply()
                if turn != self.turn_id:
                    return
            else:
                turn = self.turn_id
            await self._send_to_tts(self.config.greeting, True, turn)
            await self._send_transcript(
                "assistant", self.config.greeting, True, 100
            )

    @agent_event_handler(UserLeftEvent)
    async def _on_user_left(self, event: UserLeftEvent):
        self._rtc_user_count -= 1

    @agent_event_handler(ToolRegisterEvent)
    async def _on_tool_register(self, event: ToolRegisterEvent):
        await self.agent.register_llm_tool(event.tool, event.source)

    @agent_event_handler(ASRResultEvent)
    async def _on_asr_result(self, event: ASRResultEvent):
        self.session_id = event.metadata.get("session_id", "100")
        stream_id = int(self.session_id)
        if not event.text:
            return
        if event.final:
            if self.config.spectrum_avatar:
                turn = await self._prepare_spectrum_reply()
            else:
                self.turn_id += 1
                turn = self.turn_id
            if turn == self.turn_id:
                await self.agent.queue_llm_input(event.text, turn)
        await self._send_transcript("user", event.text, event.final, stream_id)

    async def _prepare_spectrum_reply(self) -> int:
        self.turn_id += 1
        turn = self.turn_id
        self.sentence_fragment = ""
        async with self._turn_lock:
            if turn == self.turn_id:
                await self._avatar_cmd("prepare_reply", {"turn_id": turn})
        return turn

    @agent_event_handler(LLMResponseEvent)
    async def _on_llm_response(self, event: LLMResponseEvent):
        if self.config.spectrum_avatar and event.turn_id != self.turn_id:
            return
        if not event.is_final and event.type == "message":
            sentences, self.sentence_fragment = parse_sentences(
                self.sentence_fragment, event.delta
            )
            for s in sentences:
                await self._send_to_tts(s, False, event.turn_id)
        elif (
            self.config.spectrum_avatar
            and event.is_final
            and event.type == "message"
        ):
            tail, self.sentence_fragment = self.sentence_fragment, ""
            await self._send_to_tts(tail, True, event.turn_id)

        await self._send_transcript(
            "assistant",
            event.text,
            event.is_final,
            100,
            data_type=("reasoning" if event.type == "reasoning" else "text"),
        )

    @agent_event_handler(VadStartOfSentenceEvent)
    async def _on_vad_start_of_sentence(self, event: VadStartOfSentenceEvent):
        self.ten_env.log_info(
            "[MainControlExtension] Start of sentence detected"
        )
        if not self.config.spectrum_avatar:
            await self._interrupt()
            return
        # Invalidate pending preparation immediately, but finish flushing before
        # the next reply can reach the LLM.
        self.turn_id += 1
        async with self._turn_lock:
            try:
                await self._avatar_cmd("start_of_sentence")
            finally:
                await self._interrupt()

    @agent_event_handler(VadEndOfSentenceEvent)
    async def _on_vad_end_of_sentence(self, _event: VadEndOfSentenceEvent):
        if self.config.spectrum_avatar:
            async with self._turn_lock:
                await self._avatar_cmd("end_of_sentence")

    async def _avatar_cmd(self, name: str, payload=None):
        result, err = await _send_cmd(
            self.ten_env, name, self.config.spectrum_avatar, payload
        )
        if err or not result or result.get_status_code() != StatusCode.OK:
            raise RuntimeError(f"Spectrum command failed: {name}")

    async def on_start(self, ten_env: AsyncTenEnv):
        ten_env.log_info("[MainControlExtension] on_start")

    async def on_stop(self, ten_env: AsyncTenEnv):
        ten_env.log_info("[MainControlExtension] on_stop")
        self.stopped = True
        await self.agent.stop()

    async def on_cmd(self, ten_env: AsyncTenEnv, cmd: Cmd):
        await self.agent.on_cmd(cmd)

    async def on_data(self, ten_env: AsyncTenEnv, data: Data):
        await self.agent.on_data(data)

    # === helpers ===
    async def _send_transcript(
        self,
        role: str,
        text: str,
        final: bool,
        stream_id: int,
        data_type: Literal["text", "reasoning"] = "text",
    ):
        """
        Sends the transcript (ASR or LLM output) to the message collector.
        """
        if data_type == "text":
            await _send_data(
                self.ten_env,
                "message",
                "message_collector",
                {
                    "data_type": "transcribe",
                    "role": role,
                    "text": text,
                    "text_ts": int(time.time() * 1000),
                    "is_final": final,
                    "stream_id": stream_id,
                },
            )
        elif data_type == "reasoning":
            await _send_data(
                self.ten_env,
                "message",
                "message_collector",
                {
                    "data_type": "raw",
                    "role": role,
                    "text": json.dumps(
                        {
                            "type": "reasoning",
                            "data": {
                                "text": text,
                            },
                        }
                    ),
                    "text_ts": int(time.time() * 1000),
                    "is_final": final,
                    "stream_id": stream_id,
                },
            )
        self.ten_env.log_info(
            f"[MainControlExtension] Sent transcript: {role}, final={final}, text={text}"
        )

    async def _send_to_tts(
        self, text: str, is_final: bool, turn_id: int | None = None
    ):
        """
        Sends a sentence to the TTS system.
        """
        if (
            self.config.spectrum_avatar
            and turn_id is not None
            and turn_id != self.turn_id
        ):
            return
        request_id = f"tts-request-{self.turn_id}"
        await _send_data(
            self.ten_env,
            "tts_text_input",
            "tts",
            {
                "request_id": request_id,
                "text": text,
                "text_input_end": is_final,
                "metadata": self._current_metadata(),
            },
        )
        self.ten_env.log_info(
            f"[MainControlExtension] Sent to TTS: is_final={is_final}, text={text}"
        )

    async def _interrupt(self):
        """
        Interrupts ongoing LLM and TTS generation. Typically called when user speech is detected.
        """
        self.sentence_fragment = ""
        await self.agent.flush_llm()
        await _send_data(
            self.ten_env, "tts_flush", "tts", {"flush_id": str(uuid.uuid4())}
        )
        await _send_cmd(self.ten_env, "flush", "agora_rtc")
        self.ten_env.log_info("[MainControlExtension] Interrupt signal sent")
