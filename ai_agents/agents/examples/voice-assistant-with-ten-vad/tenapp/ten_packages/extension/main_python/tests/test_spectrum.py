import asyncio
from unittest.mock import AsyncMock, Mock

import pytest

from ten_packages.extension.main_python import extension
from ten_packages.extension.main_python.agent.events import (
    ASRResultEvent,
    LLMResponseEvent,
    VadStartOfSentenceEvent,
)


@pytest.fixture
def controller(monkeypatch):
    main = extension.MainControlExtension("main_control")
    main.config = extension.MainControlConfig(spectrum_avatar="avatar")
    main.ten_env = Mock()
    main.agent = AsyncMock()
    main._send_transcript = AsyncMock()
    monkeypatch.setattr(extension, "_send_data", AsyncMock())
    monkeypatch.setattr(extension, "_send_cmd", AsyncMock())
    main._avatar_cmd = AsyncMock()
    return main


def final(text):
    return ASRResultEvent(text=text, final=True, metadata={})


def test_consecutive_finals_discard_unfinished_text(controller):
    async def scenario():
        await controller._on_asr_result(final("first"))
        await controller._on_llm_response(
            LLMResponseEvent(delta="old", text="old", is_final=False, turn_id=1)
        )
        await controller._on_asr_result(final("second"))
        await controller._on_llm_response(
            LLMResponseEvent(delta="", text="old", is_final=True, turn_id=1)
        )
        await controller._on_llm_response(
            LLMResponseEvent(
                delta="new.", text="new.", is_final=False, turn_id=2
            )
        )
        assert extension._send_data.await_args.args[-1]["text"] == "new."

    asyncio.run(scenario())


@pytest.mark.parametrize("interrupt_first", [False, True])
def test_barge_in_during_reply_transition(controller, interrupt_first):
    async def scenario():
        entered = asyncio.Event()
        release = asyncio.Event()
        actions = []

        async def avatar_cmd(name, *_args):
            actions.append(name)
            entered.set()
            await release.wait()

        controller._avatar_cmd.side_effect = avatar_cmd
        controller.agent.flush_llm.side_effect = lambda: actions.append("flush")
        controller.agent.queue_llm_input.side_effect = (
            lambda *_: actions.append("queue")
        )
        reply = controller._on_asr_result(final("question"))
        interrupt = controller._on_vad_start_of_sentence(
            VadStartOfSentenceEvent()
        )
        first, second = (
            (interrupt, reply) if interrupt_first else (reply, interrupt)
        )
        pending = asyncio.create_task(first)
        await entered.wait()
        following = asyncio.create_task(second)
        await asyncio.sleep(0)
        release.set()
        await asyncio.gather(pending, following)
        if interrupt_first:
            assert actions == [
                "start_of_sentence",
                "flush",
                "prepare_reply",
                "queue",
            ]
        else:
            assert actions == ["prepare_reply", "start_of_sentence", "flush"]

    asyncio.run(scenario())
