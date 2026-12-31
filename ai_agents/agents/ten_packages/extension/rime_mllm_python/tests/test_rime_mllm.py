"""What Prism receives, and what the rest of the graph receives, in a call."""

import asyncio
import json
import time
from collections.abc import Awaitable, Callable

import pytest
from pydantic import ValidationError
from ten_runtime import (
    AsyncExtensionTester,
    AsyncTenEnvTester,
    AudioFrame,
    AudioFrameDataFmt,
    Cmd,
    Data,
)

from .. import extension as rime
from ..config import DEFAULT_ACKNOWLEDGMENT_PHRASES, RimeRealtimeConfig
from ..state import UNKNOWN_OUTCOME
from .mock_server import MockPrism, caller, finish, refused, reply

TOOL = {
    "name": "get_weather",
    "description": "Weather",
    "parameters": [
        {
            "name": "city",
            "type": "string",
            "description": "City",
            "required": True,
        }
    ],
}
FATAL = -1000


class Session(AsyncExtensionTester):
    """Runs one scenario, recording everything the extension sends."""

    def __init__(self, scenario, server: MockPrism):
        super().__init__()
        self._scenario = scenario
        self.server = server
        self.env: AsyncTenEnvTester = None  # type: ignore[assignment]
        self.data: list[tuple[str, dict]] = []
        self.audio_bytes = 0
        self.audio_rates: set[int] = set()
        self.run_tool: Callable[[dict], Awaitable[str | None]] | None = None
        self.failure: Exception | None = None

    async def on_start(self, ten_env: AsyncTenEnvTester) -> None:
        self.env = ten_env
        asyncio.create_task(self._run())

    async def _run(self) -> None:
        try:
            await asyncio.wait_for(self._scenario(self, self.server), 5)
        except Exception as exc:
            self.failure = exc
        finally:
            self.env.stop_test()

    async def on_data(self, ten_env: AsyncTenEnvTester, data: Data) -> None:
        raw, _ = data.get_property_to_json("")
        payload = json.loads(raw or "{}")
        self.data.append((data.get_name(), payload))
        if data.get_name() == "mllm_server_function_call" and self.run_tool:
            asyncio.create_task(self._answer_call(payload))

    async def _answer_call(self, call: dict) -> None:
        assert self.run_tool is not None
        output = await self.run_tool(call)
        if output is not None:
            await self.send(
                "mllm_client_function_call_output",
                {"call_id": call["call_id"], "output": output},
            )

    async def on_audio_frame(
        self, ten_env: AsyncTenEnvTester, audio_frame: AudioFrame
    ) -> None:
        self.audio_rates.add(audio_frame.get_sample_rate())
        self.audio_bytes += len(audio_frame.get_buf())

    def of(self, name: str) -> list[dict]:
        return [payload for kind, payload in self.data if kind == name]

    def user_captions(self) -> list[tuple[str, bool, int | None]]:
        return [
            (d["content"], d["final"], d["metadata"].get("turn_id"))
            for d in self.of("mllm_server_input_transcript")
        ]

    def captions(self) -> list[tuple[str, bool, int, bool]]:
        """The assistant's: content, final, turn, and whether interrupted."""
        return [
            (
                d["content"],
                d["final"],
                d["metadata"]["turn_id"],
                d["metadata"].get("interrupted", False),
            )
            for d in self.of("mllm_server_output_transcript")
        ]

    def errors(self) -> list[str]:
        return [d["vendor_info"]["code"] for d in self.of("error")]

    def fatal(self) -> list[str]:
        return [
            d["vendor_info"]["code"]
            for d in self.of("error")
            if d["code"] == FATAL
        ]

    async def until(self, condition, timeout: float = 1.5) -> None:
        deadline = time.monotonic() + timeout
        while not condition():
            assert time.monotonic() < deadline, self.data
            await asyncio.sleep(0.01)

    async def send(self, name: str, payload: dict) -> None:
        data = Data.create(name)
        data.set_property_from_json("", json.dumps(payload))
        await self.env.send_data(data)

    async def text(self, role: str, content: str) -> None:
        await self.item(role, content)
        await self.send("mllm_client_request_create_response", {})

    async def item(self, role: str, content: str) -> None:
        await self.send(
            "mllm_client_request_message_item",
            {"message": {"role": role, "content": content}},
        )

    async def context(self, *messages: tuple[str, str]) -> None:
        await self.send(
            "mllm_client_set_message_context",
            {
                "messages": [
                    {"role": role, "content": content}
                    for role, content in messages
                ]
            },
        )

    async def register(self, tool: dict) -> None:
        await self.send("mllm_client_request_register_tool", {"tool": tool})

    async def hear(self, pcm: bytes, rate: int = 16000) -> None:
        frame = AudioFrame.create("pcm_frame")
        frame.set_sample_rate(rate)
        frame.set_bytes_per_sample(2)
        frame.set_number_of_channels(1)
        frame.set_data_fmt(AudioFrameDataFmt.INTERLEAVE)
        frame.set_samples_per_channel(len(pcm) // 2)
        frame.alloc_buf(len(pcm))
        buffer = frame.lock_buf()
        buffer[:] = pcm
        frame.unlock_buf(buffer)
        await self.env.send_audio_frame(frame)

    async def flush(self) -> None:
        result, _ = await self.env.send_cmd(Cmd.create("flush"))
        assert result is not None


def run(scenario, *, setup=None, **config) -> tuple[Session, MockPrism]:
    with MockPrism() as server:
        if setup:
            setup(server)
        session = Session(scenario, server)
        properties = {"endpoint": server.url, "api_key": "SECRET-KEY"}
        session.set_test_mode_single(
            "rime_mllm_python", json.dumps(properties | config)
        )
        session.run()
        if session.failure is not None:
            raise session.failure
        return session, server


async def connected(session: Session, server: MockPrism) -> None:
    """A typed turn; Prism is then ready and busy with it."""
    await session.text("user", "Hi.")
    await server.until(lambda: server.requests("user_text"))


async def asked(
    session: Session, server: MockPrism, text: str = "A story?"
) -> None:
    await connected(session, server)
    await server.say(*caller("u1", text))
    await session.until(lambda: (text, True, 1) in session.user_captions())


def answered(text: str, seconds: float, **kwargs) -> list[dict]:
    return reply("r1", text, seconds, answers=["u1"], **kwargs)


# ---------- starting ----------


def test_the_session_is_set_up_once_with_the_context():
    async def talk(session, server):
        await session.context(("user", "I am Ann."), ("assistant", "Hi Ann."))
        await connected(session, server)

    session, server = run(
        talk,
        voice="celeste",
        prompt="Be kind.",
        params={
            "speed": 1.1,
            "made_up": 1,
            "model": "prism",
            "turn_detection": {"eagerness": "low", "type": "server_vad"},
        },
    )
    [update] = server.of_type("session.update")
    assert update["session"] == {
        "voice": "celeste",
        "speed": 1.1,
        "instructions": "Be kind.",
        "tools": [],
        "turn_detection": {
            "acknowledgment_phrases": DEFAULT_ACKNOWLEDGMENT_PHRASES,
            "eagerness": "low",
        },
        "prism_client_caps": ["playback_drained"],
    }
    history = [e["item"] for e in server.of_type("conversation.item.create")]
    assert history == [
        {"type": "message", "role": "user", "text": "I am Ann."},
        {"type": "message", "role": "assistant", "text": "Hi Ann."},
    ]
    [headers] = server.headers
    sent = [v for name, v in headers if name.lower() == "authorization"]
    assert sent == ["Bearer SECRET-KEY"]
    assert [name for name, _ in headers if name.lower() == "x-request-id"]
    assert len(session.of("mllm_server_session_ready")) == 1


def test_audio_in_another_format_is_refused_once():
    async def speak(session, server):
        await server.until(lambda: server.of_type("session.update"))
        await session.hear(b"\x05\x00" * 4800, rate=48000)
        await session.hear(b"\x05\x00" * 4800, rate=48000)
        await session.until(session.errors)
        await asyncio.sleep(0.1)

    session, server = run(speak)
    assert session.errors() == ["invalid_audio"]
    assert session.fatal() == []
    assert b"\x05\x00" not in bytes(server.audio)


def test_caller_audio_outlasts_a_refused_connection(monkeypatch):
    monkeypatch.setattr(rime, "RETRY_DELAYS_SECONDS", (0.05,))

    async def speak(session, server):
        await session.hear(b"\x05\x00" * 1600)
        await server.until(lambda: b"\x05\x00" in bytes(server.audio))

    _, server = run(speak, setup=lambda s: s.refusals.append(503))
    assert server.connections == 2


def counting(start: int, samples: int) -> bytes:
    """Speech whose every sample is distinct and non-zero, to see order."""
    return b"".join((start + i).to_bytes(2, "little") for i in range(samples))


def test_caller_audio_reaches_prism_as_it_arrives():
    async def talk(session, server):
        await connected(session, server)
        pcm = counting(1, 640)
        start = time.monotonic()
        await session.hear(pcm)
        await server.until(lambda: pcm in bytes(server.audio))
        arrived = next(at for at, chunk in server.appends if chunk == pcm)
        assert arrived - start < 0.03

    run(talk)


def test_continuous_caller_audio_reaches_prism_without_silence_spliced_in():
    async def talk(session, server):
        await connected(session, server)
        pcm = counting(1, 160 * 25)
        for index in range(0, len(pcm), 320):
            await session.hear(pcm[index : index + 320])
            await asyncio.sleep(0.01)
        await server.until(lambda: pcm in bytes(server.audio))

    run(talk)


def test_silence_keeps_the_stream_going_when_the_caller_sends_nothing():
    async def talk(session, server):
        await connected(session, server)
        await asyncio.sleep(0.05)
        before = len(server.audio)
        await asyncio.sleep(0.25)
        sent = bytes(server.audio)[before:]
        assert set(sent) == {0}
        # About playback speed: 0.25 s is 8000 bytes of 16 kHz audio.
        assert 4 * 1280 <= len(sent) <= 8 * 1280

    run(talk)


def test_caller_audio_keeps_its_order_through_pauses_and_silence():
    async def talk(session, server):
        await connected(session, server)
        pcm = counting(1, 4000)
        offset = 0
        for size in [320, 1000, 1280, 2000, 50, 1500, 1850]:
            await session.hear(pcm[offset : offset + size])
            offset += size
            await asyncio.sleep(0.12 if size in (1000, 50) else 0.005)
        await server.until(
            lambda: len(bytes(server.audio).replace(b"\0\0", b"")) >= 7990
        )

    _, server = run(talk)
    audio = bytes(server.audio)
    samples = [audio[i : i + 2] for i in range(0, len(audio), 2)]
    heard = [int.from_bytes(s, "little") for s in samples if s != b"\0\0"]
    assert heard == list(range(1, 4001))


def test_a_missing_key_ends_the_session_with_a_reason():
    async def refused_(session, server):
        await session.until(session.fatal)
        await asyncio.sleep(0.05)
        assert server.connections == 0

    session, _ = run(refused_, api_key="")
    assert session.fatal() == ["missing_api_key"]


def test_an_invalid_configuration_ends_the_session():
    async def refused_(session, server):
        await session.until(session.fatal)
        assert server.connections == 0

    session, _ = run(refused_, unknown_setting=True)
    assert session.fatal() == ["invalid_config"]


def test_a_refused_first_update_ends_the_session_with_its_field():
    async def talk(session, server):
        await session.until(session.fatal)
        await asyncio.sleep(0.1)

    session, server = run(
        talk,
        setup=lambda s: s.setup_errors.append(
            {"code": "invalid_voice", "param": "session.voice"}
        ),
    )
    assert server.connections == 1
    assert session.fatal() == ["invalid_voice"]
    assert "session.voice" in session.of("error")[0]["message"]
    assert "PRIVATE" not in json.dumps(session.data)
    assert "SECRET" not in json.dumps(session.data)
    assert session.of("mllm_server_session_ready") == []


@pytest.mark.parametrize(
    ("status", "connections"), [(401, 1), (429, 2), (503, 2)]
)
def test_only_a_refusal_that_can_pass_is_tried_again(
    status, connections, monkeypatch
):
    monkeypatch.setattr(rime, "RETRY_DELAYS_SECONDS", (0.01,))

    async def talk(session, server):
        await session.until(
            lambda: session.fatal() or session.of("mllm_server_session_ready")
        )
        await asyncio.sleep(0.1)

    session, server = run(talk, setup=lambda s: s.refusals.append(status))
    assert server.connections == connections
    assert session.errors() == [f"http_{status}"]
    assert bool(session.fatal()) == (status == 401)


def test_a_problem_that_does_not_pass_ends_the_session(monkeypatch):
    monkeypatch.setattr(rime, "RETRY_DELAYS_SECONDS", (0.01,))

    async def talk(session, server):
        await session.until(session.fatal)

    session, server = run(
        talk, setup=lambda s: s.refusals.extend([503] * 9), retries=2
    )
    assert server.connections == 3
    assert session.fatal() == ["unreachable"]


def test_a_redirected_upgrade_is_never_followed():
    """A redirect would take the session past the endpoint check."""

    def elsewhere(server: MockPrism) -> None:
        # Another origin: the same server under another name.
        server.redirects.append(
            server.url.replace("ws://127.0.0.1", "http://localhost")
        )

    async def talk(session, server):
        await session.text("user", "Hi.")
        await session.until(
            lambda: session.fatal() or server.requests("user_text")
        )

    session, server = run(talk, setup=elsewhere)
    assert server.connections == 1
    assert session.fatal() == ["redirect_refused"]
    assert server.requests("user_text") == []


# ---------- turns ----------


def test_one_spoken_question_and_answer_is_one_turn():
    async def talk(session, server):
        await asked(session, server)
        await server.say(*answered("Once.", 0.6))
        await asyncio.sleep(0.1)
        # The turn ends when its last sample has played, not when Prism is
        # done writing it.
        assert len(session.captions()) == 1
        await session.until(lambda: len(session.captions()) == 2)

    session, _ = run(talk)
    assert session.user_captions() == [("A s", False, 1), ("A story?", True, 1)]
    assert session.captions() == [
        ("Once.", False, 1, False),
        ("Once.", True, 1, False),
    ]
    assert session.audio_bytes == 28800
    assert session.audio_rates == {24000}


def test_a_late_caller_transcript_still_reaches_the_graph():
    async def talk(session, server):
        await connected(session, server)
        await server.say(
            {
                "type": "conversation.item.input_audio_transcription"
                ".completed",
                "item_id": "u9",
                "transcript": "A late transcript",
            }
        )
        await session.until(session.user_captions)

    session, _ = run(talk)
    assert session.user_captions() == [("A late transcript", True, None)]


@pytest.mark.parametrize("done_first", [True, False])
def test_playback_is_reported_drained_only_after_its_last_sample(done_first):
    async def talk(session, server):
        await asked(session, server)
        events = answered("Once upon a time.", 0.2)
        done = events[-1]
        await server.say(*(events if done_first else events[:-1]))
        start = time.monotonic()
        if not done_first:
            await asyncio.sleep(0.3)
            assert server.of_type("prism.playback.drained") == []
            await server.say(done)
        await server.until(lambda: server.of_type("prism.playback.drained"))
        assert time.monotonic() - start >= 0.18

    _, server = run(talk)
    [drained] = server.of_type("prism.playback.drained")
    assert drained["drain_token"] == "drn_r1"


def test_speech_is_handed_on_at_playback_speed():
    async def talk(session, server):
        await asked(session, server)
        await server.say(*answered("Once upon a time.", 1.5))
        await asyncio.sleep(0.3)
        # 0.4 s ahead of playback, then real time: never all at once.
        assert 0 < session.audio_bytes <= 48000
        await session.until(lambda: session.audio_bytes == 72000, 2.5)

    run(talk)


def test_a_reply_without_audio_still_ends_its_turn():
    async def talk(session, server):
        await asked(session, server)
        await server.say(*answered("Sorry?", 0))
        await session.until(lambda: len(session.captions()) == 2)

    session, server = run(talk)
    assert session.captions()[-1] == ("Sorry?", True, 1, False)
    assert server.of_type("prism.playback.drained") == []


def test_one_reply_to_two_caller_turns_is_captioned_once():
    async def talk(session, server):
        await connected(session, server)
        await server.say(
            *caller("u1", "Hello."), *caller("u2", "Are you there?")
        )
        await server.say(*reply("r1", "Yes.", 0.05, answers=["u1", "u2"]))
        await session.until(lambda: len(session.captions()) == 2)

    session, _ = run(talk)
    assert session.captions() == [
        ("Yes.", False, 2, False),
        ("Yes.", True, 2, False),
    ]


# ---------- interruptions ----------


async def interrupted(session: Session, server: MockPrism) -> None:
    await asked(session, server)
    await server.say(
        *answered("Once upon a time there was a fox.", 3, end=False)
    )
    await session.until(lambda: session.audio_bytes >= 24000)
    await server.say(
        {"type": "input_audio_buffer.speech_started", "item_id": "u2"}
    )
    await server.until(lambda: server.of_type("conversation.item.truncate"))
    await session.until(lambda: session.of("mllm_server_interrupted"))


def test_caller_speech_over_a_reply_stops_it_and_says_how_much_was_heard():
    async def talk(session, server):
        await interrupted(session, server)
        sent = session.audio_bytes
        await server.say(answered("", 1)[2] | {"type": "response.audio.delta"})
        await server.say(*finish("r1", "Once upon", status="cancelled"))
        await asyncio.sleep(0.1)
        assert session.audio_bytes == sent

    session, server = run(talk)
    [truncate] = server.of_type("conversation.item.truncate")
    assert truncate["item_id"] == "msg_r1"
    assert 0 < truncate["audio_end_ms"] < 1000
    [interrupt] = session.of("mllm_server_interrupted")
    assert interrupt["metadata"]["turn_id"] == 2
    assert session.captions()[-1] == (
        "Once upon a time there was a fox.",
        True,
        1,
        True,
    )
    assert server.of_type("prism.playback.drained") == []
    assert server.of_type("response.cancel") == []


def test_speech_when_nothing_plays_needs_no_interruption():
    async def talk(session, server):
        await asked(session, server)
        await server.say(*answered("Once.", 0.05))
        await session.until(lambda: len(session.captions()) == 2)
        await server.say(*caller("u2", "Thanks."))
        await session.until(
            lambda: ("Thanks.", True, 2) in session.user_captions()
        )

    session, server = run(talk)
    assert session.of("mllm_server_interrupted") == []
    assert server.of_type("conversation.item.truncate") == []


def test_a_flush_stops_prism_and_keeps_what_was_heard():
    async def talk(session, server):
        await asked(session, server)
        await server.say(
            *answered("Once upon a time there was a fox.", 1, end=False)
        )
        await session.until(lambda: session.audio_bytes >= 36000)
        await session.flush()
        await server.until(lambda: server.of_type("conversation.item.truncate"))
        await server.say(
            *finish(
                "r1", "Once upon a time there was a fox.", status="cancelled"
            )
        )
        await server.until(lambda: server.of_type("prism.playback.drained"))
        await server.until(
            lambda: len(server.of_type("conversation.item.create")) == 1
        )

    session, server = run(talk, setup=lambda s: setattr(s, "kept_text", ""))
    assert len(server.of_type("response.cancel")) == 1
    [truncate] = server.of_type("conversation.item.truncate")
    assert 200 < truncate["audio_end_ms"] < 800
    [restored] = server.of_type("conversation.item.create")
    assert restored["item"]["role"] == "assistant"
    text = restored["item"]["text"]
    assert "Once upon a time there was a fox.".startswith(text)
    assert 0 < len(text) < 20
    assert session.of("mllm_server_interrupted") == []


def test_a_flush_drops_speech_queued_before_it():
    async def talk(session, server):
        await connected(session, server)
        await session.text("assistant", "Your table is booked.")
        await asyncio.sleep(0.05)
        await session.flush()
        await server.say({"type": "prism.typed_input.ready"})
        await asyncio.sleep(0.1)

    _, server = run(talk)
    assert server.requests("proactive") == []


def test_a_reply_asked_for_before_a_flush_never_speaks():
    async def talk(session, server):
        await session.text("assistant", "Your table is booked.")
        await server.until(lambda: server.requests("proactive"))
        await session.flush()
        request = server.requests("proactive")[0]["event_id"]
        await server.say(
            *reply("r1", "Your table is booked.", 0.1, request=request)
        )
        await server.until(lambda: server.of_type("response.cancel"))
        await asyncio.sleep(0.1)

    session, server = run(talk)
    [cancel] = server.of_type("response.cancel")
    assert cancel["response_id"] == "r1"
    assert session.audio_bytes == 0
    assert session.captions() == []


@pytest.mark.parametrize("assistant", [False, True], ids=["greeting", "speak"])
def test_caller_speech_stops_speech_prism_had_not_started(assistant):
    async def talk(session, server):
        if assistant:
            await session.text("assistant", "Your table is booked.")
        else:
            await session.send("mllm_client_request_create_response", {})
        await server.until(lambda: server.requests("proactive"))
        request = server.requests("proactive")[0]["event_id"]
        await server.say(
            {"type": "input_audio_buffer.speech_started", "item_id": "u1"}
        )
        await server.say(
            *reply("r1", "Your table is booked.", 0.05, request=request)
        )
        await server.until(lambda: server.of_type("response.cancel"))
        await asyncio.sleep(0.1)

    session, server = run(talk)
    [cancel] = server.of_type("response.cancel")
    assert cancel["response_id"] == "r1"
    assert session.audio_bytes == 0
    assert session.captions() == []


def test_speech_the_caller_spoke_over_is_not_asked_for_after_a_reconnect(
    monkeypatch,
):
    monkeypatch.setattr(rime, "RETRY_DELAYS_SECONDS", (0.01,))

    async def talk(session, server):
        await session.text("assistant", "Your table is booked.")
        await server.until(lambda: server.requests("proactive"))
        await server.say(
            {"type": "input_audio_buffer.speech_started", "item_id": "u1"}
        )
        await asyncio.sleep(0.05)
        await server.drop()
        await server.until(lambda: len(server.requests("proactive")) == 2)
        request = server.requests("proactive")[1]["event_id"]
        await server.say(*reply("r2", "Sorry, go on.", 0, request=request))
        await server.say({"type": "prism.typed_input.ready"})
        await asyncio.sleep(0.1)

    _, server = run(talk)
    first, again = server.requests("proactive")
    assert "word for word" in first["response"]["prism_instruction"]
    assert again["_session"] == "sess_2"
    assert "Continue" in again["response"]["prism_instruction"]


def test_with_interruption_off_the_caller_does_not_stop_a_reply():
    async def talk(session, server):
        await asked(session, server)
        await server.say(*answered("Once upon a time.", 0.3))
        await session.until(lambda: session.audio_bytes)
        await server.say(
            {"type": "input_audio_buffer.speech_started", "item_id": "u2"}
        )
        await session.until(lambda: session.audio_bytes == 14400)

    session, server = run(
        talk, params={"turn_detection": {"interrupt_response": False}}
    )
    assert session.of("mllm_server_interrupted") == []
    assert server.of_type("conversation.item.truncate") == []


# ---------- text ----------


def test_assistant_text_is_said_word_for_word_once_prism_is_ready():
    async def talk(session, server):
        await session.text("assistant", "Hello, I am Ada.")
        await server.until(lambda: server.requests("proactive"))
        await asyncio.sleep(0.05)

    _, server = run(talk)
    [nudge] = server.requests("proactive")
    instruction = nudge["response"]["prism_instruction"]
    assert "word for word" in instruction
    assert '"Hello, I am Ada."' in instruction
    names = [e["type"] for e in server.events]
    assert names.index("session.update") < names.index("response.create")


def test_a_response_with_nothing_to_say_lets_prism_speak_first():
    async def talk(session, server):
        await session.send("mllm_client_request_create_response", {})
        await server.until(lambda: server.requests("proactive"))

    _, server = run(talk)
    [nudge] = server.requests("proactive")
    assert nudge["response"] == {"metadata": {"prism_cause": "proactive"}}


@pytest.mark.parametrize(
    ("code", "sent"), [("instructions_busy", 2), ("nudge_superseded", 1)]
)
def test_a_greeting_prism_was_too_busy_for_is_said_at_the_next_ready(
    code, sent
):
    async def talk(session, server):
        await session.text("assistant", "Hello.")
        await server.until(lambda: server.requests("proactive"))
        first = server.requests("proactive")[0]["event_id"]
        await server.say(refused(first, code))
        await asyncio.sleep(0.05)
        await server.say({"type": "prism.typed_input.ready"})
        await asyncio.sleep(0.1)

    _, server = run(talk)
    assert len(server.requests("proactive")) == sent


def test_caller_text_is_a_typed_turn_after_its_history():
    async def talk(session, server):
        await connected(session, server)
        request = server.requests("user_text")[0]["event_id"]
        await server.say(*reply("r1", "Hello.", 0, request=request))
        await server.say({"type": "prism.typed_input.ready"})
        await session.item("assistant", "We spoke yesterday.")
        await session.text("user", "Still there?")
        await server.until(lambda: len(server.requests("user_text")) == 2)

    _, server = run(talk)
    texts = [
        e["response"]["prism_input_text"] for e in server.requests("user_text")
    ]
    assert texts == ["Hi.", "Still there?"]
    [history] = server.of_type("conversation.item.create")
    assert history["item"] == {
        "type": "message",
        "role": "assistant",
        "text": "We spoke yesterday.",
    }


def test_text_too_long_is_refused_whole():
    async def talk(session, server):
        await connected(session, server)
        await session.text("user", "é" * 65537)
        await session.until(session.errors)

    session, server = run(talk)
    assert session.errors() == ["text_too_long"]
    assert len(server.requests("user_text")) == 1


# ---------- tools ----------


def weather(output='{"temp": 19}', release=None):
    async def tool(_call):
        if release is not None:
            await release.wait()
        return output

    return tool


async def with_tool(session: Session, server: MockPrism) -> None:
    await asked(session, server)
    await session.register(TOOL)
    await server.until(lambda: len(server.of_type("session.update")) == 2)


def test_a_tool_round_is_one_turn():
    async def talk(session, server):
        release = asyncio.Event()
        session.run_tool = weather(release=release)
        await with_tool(session, server)
        await server.say(
            *answered("One moment.", 0.1, calls=[("c1", "get_weather")])
        )
        await server.until(lambda: server.of_type("prism.playback.drained"))
        await asyncio.sleep(0.05)
        assert [c[1] for c in session.captions()] == [False]
        assert server.requests("tool_continuation") == []
        release.set()
        await server.until(lambda: server.requests("tool_continuation"))
        request = server.requests("tool_continuation")[0]["event_id"]
        await server.say(*reply("r2", "It is 19.", 0.1, request=request))
        await session.until(lambda: session.captions()[-1][1])

    session, server = run(talk)
    [offered] = server.of_type("session.update")[-1]["session"]["tools"]
    assert offered == {
        "type": "function",
        "name": "get_weather",
        "description": "Weather",
        "parameters": {
            "type": "object",
            "properties": {"city": {"type": "string", "description": "City"}},
            "required": ["city"],
        },
    }
    [call] = session.of("mllm_server_function_call")
    assert (call["call_id"], call["name"]) == ("c1", "get_weather")
    assert json.loads(call["arguments"]) == {"city": "Paris"}
    [result] = server.of_type("conversation.item.create")
    assert result["item"] == {
        "type": "function_call_output",
        "call_id": "c1",
        "output": '{"temp": 19}',
    }
    [cont] = server.requests("tool_continuation")
    assert cont["response"]["metadata"]["prism_parent_response_id"] == "r1"
    # Filler and answer share one caption, which ends once.
    assert session.captions() == [
        ("One moment.", False, 1, False),
        ("One moment. It is 19.", False, 1, False),
        ("One moment. It is 19.", True, 1, False),
    ]


def test_a_continuation_prism_was_not_ready_for_is_sent_again(monkeypatch):
    monkeypatch.setattr(rime, "CONTINUATION_RETRY_SECONDS", 0.05)

    async def talk(session, server):
        session.run_tool = weather()
        await with_tool(session, server)
        await server.say(
            *answered("One moment.", 0.05, calls=[("c1", "get_weather")])
        )
        await server.until(lambda: server.requests("tool_continuation"))
        first = server.requests("tool_continuation")[0]["event_id"]
        await server.say(refused(first, "tool_continuation_not_ready"))
        await server.until(
            lambda: len(server.requests("tool_continuation")) == 2
        )

    session, _ = run(talk)
    assert session.errors() == []


def test_parallel_calls_are_continued_once_after_every_result():
    async def talk(session, server):
        release = asyncio.Event()

        async def tool(call):
            if call["call_id"] == "c2":
                await release.wait()
            return "19"

        session.run_tool = tool
        await with_tool(session, server)
        await server.say(
            *answered(
                "", 0, calls=[("c1", "get_weather"), ("c2", "get_weather")]
            )
        )
        await server.until(lambda: server.of_type("conversation.item.create"))
        await asyncio.sleep(0.05)
        assert server.requests("tool_continuation") == []
        release.set()
        await server.until(lambda: server.requests("tool_continuation"))
        await asyncio.sleep(0.05)

    _, server = run(talk)
    assert len(server.of_type("conversation.item.create")) == 2
    assert len(server.requests("tool_continuation")) == 1


GESTURE = {
    "name": "perform_gesture",
    "description": "Gesture",
    "parameters": [],
    "silent_result": True,
}


async def with_tools(session: Session, server: MockPrism, *tools) -> None:
    await asked(session, server)
    for tool in tools:
        await session.register(tool)
    await server.until(
        lambda: len(server.of_type("session.update")) == 1 + len(tools)
    )


def outputs(server: MockPrism) -> dict[str, str]:
    return {
        sent["item"]["call_id"]: sent["item"]["output"]
        for sent in server.of_type("conversation.item.create")
    }


NOTED = f"performed wave; {rime.SILENT_RESULT_NOTE}"


@pytest.mark.parametrize(
    ("text", "calls", "tools", "expected"),
    [
        (
            "Otters hold hands.",
            [("c1", "perform_gesture")],
            [GESTURE],
            {"c1": NOTED},
        ),
        ("", [("c1", "perform_gesture")], [GESTURE], {"c1": NOTED}),
        (
            "One moment.",
            [("c1", "perform_gesture"), ("c2", "get_weather")],
            [GESTURE, TOOL],
            {"c1": NOTED, "c2": "performed wave"},
        ),
        (
            "One moment.",
            [("c1", "perform_gesture")],
            [GESTURE, {**GESTURE, "silent_result": False}],
            {"c1": "performed wave"},
        ),
    ],
    ids=[
        "after_spoken_words",
        "nothing_said_yet",
        "an_ordinary_tool_in_the_round",
        "flag_removed",
    ],
)
def test_a_gesture_round_is_continued_and_told_how_to_go_on(
    text, calls, tools, expected
):
    """What the caller asked for after the gesture is said in the continuation."""

    async def talk(session, server):
        session.run_tool = weather("performed wave")
        await with_tools(session, server, *tools)
        await server.say(*answered(text, 0.05 if text else 0, calls=calls))
        await server.until(lambda: server.requests("tool_continuation"))

    _, server = run(talk)
    assert len(server.requests("tool_continuation")) == 1
    assert outputs(server) == expected


def test_a_gesture_prism_stopped_waiting_for_is_reported():
    async def talk(session, server):
        release = asyncio.Event()
        session.run_tool = weather("performed wave", release=release)
        await with_tools(session, server, GESTURE, TOOL)
        await server.say(
            *answered(
                "Otters hold hands.", 0.05, calls=[("c1", "perform_gesture")]
            )
        )
        await server.until(lambda: server.of_type("prism.playback.drained"))
        await server.say(
            refused(
                None,
                "tool_result_timeout",
                "tool_roundtrip",
                owner={"response_id": "r1"},
            ),
            {"type": "prism.typed_input.ready"},
        )
        release.set()
        await server.until(lambda: server.requests("proactive"))

    _, server = run(talk)
    [nudge] = server.requests("proactive")
    assert nudge["response"]["prism_call_id"] == "c1"
    assert server.requests("tool_continuation") == []


@pytest.mark.parametrize(
    ("output", "expected"),
    [
        ("", rime.SILENT_RESULT_NOTE),
        ('{"error": "avatar not ready"}', '{"error": "avatar not ready"}'),
    ],
    ids=["empty_output", "error_output"],
)
def test_a_silent_output_keeps_what_the_tool_said(output, expected):
    async def talk(session, server):
        session.run_tool = weather(output)
        await with_tools(session, server, GESTURE)
        await server.say(*answered("", 0, calls=[("c1", "perform_gesture")]))
        await server.until(lambda: server.of_type("conversation.item.create"))

    _, server = run(talk)
    assert outputs(server) == {"c1": expected}


def test_caller_speech_during_a_tool_wait_ends_the_round():
    async def talk(session, server):
        release = asyncio.Event()
        session.run_tool = weather(release=release)
        await with_tool(session, server)
        await server.say(
            *answered("One moment.", 0.05, calls=[("c1", "get_weather")])
        )
        await server.until(lambda: server.of_type("prism.playback.drained"))
        await server.say(
            {"type": "input_audio_buffer.speech_started", "item_id": "u2"}
        )
        await session.until(lambda: session.of("mllm_server_interrupted"))
        release.set()
        await server.until(lambda: server.of_type("conversation.item.create"))
        await server.say({"type": "prism.typed_input.ready"})
        await asyncio.sleep(0.1)

    session, server = run(talk)
    [interrupt] = session.of("mllm_server_interrupted")
    assert interrupt["metadata"]["turn_id"] == 2
    assert server.requests("tool_continuation") == []
    assert session.captions()[-1] == ("One moment.", True, 1, True)


def test_a_tool_the_caller_interrupted_still_gives_prism_its_result(
    monkeypatch,
):
    monkeypatch.setattr(rime, "RETRY_DELAYS_SECONDS", (0.01,))

    def outputs(server):
        return [
            (e["_session"], json.loads(e["item"]["output"]))
            for e in server.of_type("conversation.item.create")
            if e["item"]["type"] == "function_call_output"
        ]

    async def talk(session, server):
        release = asyncio.Event()
        session.run_tool = weather(release=release)
        await with_tool(session, server)
        await server.say(
            *answered("One moment.", 0.05, calls=[("c1", "get_weather")])
        )
        await server.until(lambda: server.of_type("prism.playback.drained"))
        await server.say(
            {"type": "input_audio_buffer.speech_started", "item_id": "u2"}
        )
        await session.until(lambda: session.of("mllm_server_interrupted"))
        sent = session.audio_bytes
        release.set()
        await server.until(lambda: outputs(server))
        await server.say({"type": "prism.typed_input.ready"})
        await asyncio.sleep(0.1)
        assert session.audio_bytes == sent
        assert server.requests("tool_continuation") == []
        await server.drop()
        await server.until(lambda: len(outputs(server)) == 2)

    session, server = run(talk)
    assert len(session.of("mllm_server_function_call")) == 1
    # Sent as a late result, then replayed to the next conversation.
    assert outputs(server) == [
        ("sess_1", {"temp": 19}),
        ("sess_2", {"temp": 19}),
    ]


def test_a_call_from_a_reply_already_stopped_is_answered_not_run():
    async def talk(session, server):
        session.run_tool = weather()
        await with_tool(session, server)
        events = answered(
            "One moment.", 1, end=False, calls=[("c1", "get_weather")]
        )
        await server.say(*events[:-1])
        await session.until(lambda: session.audio_bytes)
        await session.flush()
        await server.say(events[-1])
        await server.until(lambda: server.of_type("conversation.item.create"))

    session, server = run(talk)
    assert session.of("mllm_server_function_call") == []
    [result] = server.of_type("conversation.item.create")
    assert json.loads(result["item"]["output"]) == {"error": "cancelled"}


@pytest.mark.parametrize(
    ("output", "name"),
    [
        ("x" * 300000, "get_weather"),
        ("ok", "not_offered"),
        (None, "get_weather"),
    ],
    ids=["too-large", "not-offered", "no-answer"],
)
def test_a_tool_that_did_not_work_is_reported_as_an_error(
    output, name, monkeypatch
):
    monkeypatch.setattr(rime, "TOOL_RESULT_TIMEOUT_SECONDS", 0.1)

    async def talk(session, server):
        session.run_tool = weather(output)
        await with_tool(session, server)
        await server.say(*answered("", 0, calls=[("c1", name)]))
        await server.until(lambda: server.of_type("conversation.item.create"))

    session, server = run(talk)
    [result] = server.of_type("conversation.item.create")
    assert "error" in json.loads(result["item"]["output"])
    calls = session.of("mllm_server_function_call")
    assert len(calls) == (0 if name == "not_offered" else 1)


def test_a_result_prism_stopped_waiting_for_is_reported_on_its_turn():
    async def talk(session, server):
        release = asyncio.Event()
        session.run_tool = weather(release=release)
        await with_tool(session, server)
        await server.say(
            *answered("One moment.", 0.05, calls=[("c1", "get_weather")])
        )
        await server.until(lambda: server.of_type("prism.playback.drained"))
        await server.say(
            refused(
                None,
                "tool_result_timeout",
                "tool_roundtrip",
                owner={"response_id": "r1"},
            ),
            {"type": "prism.typed_input.ready"},
        )
        release.set()
        await server.until(lambda: server.requests("proactive"))
        request = server.requests("proactive")[0]["event_id"]
        await server.say(*reply("r2", "It is 19.", 0.05, request=request))
        await session.until(lambda: session.captions()[-1][1])

    session, server = run(talk)
    [nudge] = server.requests("proactive")
    assert nudge["response"]["prism_call_id"] == "c1"
    assert server.requests("tool_continuation") == []
    assert {c[2] for c in session.captions()} == {1}
    assert [c[1] for c in session.captions()].count(True) == 1


def test_caller_speech_leaves_a_tool_result_report_to_finish_its_round():
    async def talk(session, server):
        session.run_tool = weather()
        await with_tool(session, server)
        await server.say(
            *answered("One moment.", 0.05, calls=[("c1", "get_weather")])
        )
        await server.until(lambda: server.of_type("prism.playback.drained"))
        await server.say(
            refused(
                None,
                "tool_result_timeout",
                "tool_roundtrip",
                owner={"response_id": "r1"},
            ),
            {"type": "prism.typed_input.ready"},
        )
        await server.until(lambda: server.requests("proactive"))
        request = server.requests("proactive")[0]["event_id"]
        await server.say(
            {"type": "input_audio_buffer.speech_started", "item_id": "u2"}
        )
        await server.say(*reply("r2", "It is 19.", 0.05, request=request))
        await session.until(lambda: session.captions()[-1][1])

    session, server = run(
        talk, params={"turn_detection": {"interrupt_response": False}}
    )
    assert server.of_type("response.cancel") == []
    assert session.captions()[-1] == ("One moment. It is 19.", True, 1, False)


def test_tools_registered_later_are_added_to_the_session():
    async def talk(session, server):
        await connected(session, server)
        await session.register(TOOL)
        await server.until(lambda: len(server.of_type("session.update")) == 2)

    _, server = run(talk)
    first, later = server.of_type("session.update")
    assert first["session"]["tools"] == []
    names = [tool["name"] for tool in later["session"]["tools"]]
    assert names == ["get_weather"]
    assert "eagerness" not in later["session"]["turn_detection"]
    assert "prism_client_caps" not in later["session"]


# ---------- losing the connection ----------


def test_a_lost_connection_replays_what_was_heard_and_asks_once_to_go_on(
    monkeypatch,
):
    monkeypatch.setattr(rime, "RETRY_DELAYS_SECONDS", (0.01,))

    async def talk(session, server):
        await session.context(("user", "I am Ann."))
        await asked(session, server)
        await server.say(
            *answered("Once upon a time there was a fox.", 1, end=False)
        )
        await session.until(lambda: session.audio_bytes >= 36000)
        await server.drop()
        await server.until(lambda: server.requests("proactive"), 1.5)

    session, server = run(talk)
    second = [e for e in server.events if e["_session"] == "sess_2"]
    replayed = [
        e["item"] for e in second if e["type"] == "conversation.item.create"
    ]
    assert [(i["role"], i["text"]) for i in replayed[:2]] == [
        ("user", "I am Ann."),
        ("user", "A story?"),
    ]
    [(role, heard)] = [(i["role"], i["text"]) for i in replayed[2:]]
    assert role == "assistant"
    assert 0 < len(heard) < len("Once upon a time there was a fox.")
    [nudge] = server.requests("proactive")
    assert "Continue" in nudge["response"]["prism_instruction"]
    assert [e["type"] for e in second][-1] == "response.create"
    assert session.captions()[-1][1:] == (True, 1, True)
    assert len(session.of("mllm_server_session_ready")) == 1


def test_an_interrupted_reply_is_remembered_by_the_words_it_spoke(
    monkeypatch,
):
    monkeypatch.setattr(rime, "RETRY_DELAYS_SECONDS", (0.01,))
    written = "Once upon a time there was a fox who lived far away."

    async def talk(session, server):
        await asked(session, server)
        await server.say(*answered(written, 0.5, end=False))
        await session.until(lambda: session.audio_bytes >= 24000)
        await asyncio.sleep(0.2)
        await server.say(
            {"type": "input_audio_buffer.speech_started", "item_id": "u2"}
        )
        await server.until(lambda: server.of_type("conversation.item.truncate"))
        await server.say(*finish("r1", "Once upon.", status="cancelled"))
        await asyncio.sleep(0.05)
        await server.drop()
        await server.until(
            lambda: server.connections == 2 and server.requests("proactive")
        )

    _, server = run(talk)
    second = [e for e in server.events if e["_session"] == "sess_2"]
    replayed = [
        e["item"] for e in second if e["type"] == "conversation.item.create"
    ]
    [heard] = [i["text"] for i in replayed if i["role"] == "assistant"]
    assert heard and "Once upon.".startswith(heard)


def test_a_tool_cut_off_by_a_lost_connection_is_not_run_again(monkeypatch):
    monkeypatch.setattr(rime, "RETRY_DELAYS_SECONDS", (0.01,))

    async def talk(session, server):
        release = asyncio.Event()
        session.run_tool = weather(release=release)
        await with_tool(session, server)
        await server.say(
            *answered("One moment.", 0.05, calls=[("c1", "get_weather")])
        )
        await server.until(lambda: server.of_type("prism.playback.drained"))
        await server.drop()
        await server.until(lambda: server.requests("proactive"), 1.5)
        release.set()
        await asyncio.sleep(0.1)

    session, server = run(talk)
    replayed = [e["item"] for e in server.of_type("conversation.item.create")]
    assert replayed[-2:] == [
        {
            "type": "function_call",
            "call_id": "c1",
            "name": "get_weather",
            "arguments": '{"city": "Paris"}',
        },
        {
            "type": "function_call_output",
            "call_id": "c1",
            "output": UNKNOWN_OUTCOME,
        },
    ]
    assert len(session.of("mllm_server_function_call")) == 1
    assert len(server.requests("proactive")) == 1


def test_caller_audio_waits_until_the_history_is_back(monkeypatch):
    monkeypatch.setattr(rime, "RETRY_DELAYS_SECONDS", (0.01,))

    async def talk(session, server):
        await session.context(("user", "I am Ann."))
        await connected(session, server)
        server.manual.add("conversation.item.create")
        await server.drop()
        await server.until(
            lambda: len(server.of_type("conversation.item.create")) == 2
        )
        before = len(server.audio)
        await session.hear(b"\x05\x00" * 1600)
        await asyncio.sleep(0.25)
        assert len(server.audio) == before
        event_id = server.of_type("conversation.item.create")[1]["event_id"]
        await server.say(
            {
                "type": "conversation.item.created",
                "prism_request_event_id": event_id,
            }
        )
        await server.until(lambda: b"\x05\x00" in bytes(server.audio))

    run(talk)


def test_history_too_large_to_send_does_not_hold_the_call():
    async def talk(session, server):
        await session.context(("user", "x" * (1024 * 1024)), ("user", "Ann."))
        await connected(session, server)
        await server.until(lambda: server.of_type("conversation.item.create"))

    _, server = run(talk)
    replayed = [
        e["item"]["text"] for e in server.of_type("conversation.item.create")
    ]
    assert replayed == ["Ann."]


def test_history_prism_never_acknowledges_ends_the_conversation(monkeypatch):
    monkeypatch.setattr(rime, "REPLAY_TIMEOUT_SECONDS", 0.1)
    monkeypatch.setattr(rime, "RETRY_DELAYS_SECONDS", (0.01,))

    async def talk(session, server):
        await session.context(("user", "I am Ann."))
        await connected(session, server)
        server.manual.add("conversation.item.create")
        await server.drop()
        await server.until(lambda: server.connections == 3)

    session, _ = run(talk)
    assert "replay_timeout" in session.errors()


def test_history_prism_refuses_is_replayed_without_it_before_any_input(
    monkeypatch,
):
    monkeypatch.setattr(rime, "RETRY_DELAYS_SECONDS", (0.01,))

    async def talk(session, server):
        server.refused_items["Hi Ann."] = "invalid_item"
        await session.context(("user", "I am Ann."), ("assistant", "Hi Ann."))
        await connected(session, server)

    session, server = run(talk)
    assert server.connections == 2
    [typed] = server.requests("user_text")
    second = [e for e in server.events if e["_session"] == "sess_2"]
    created = [
        i
        for i, e in enumerate(second)
        if e["type"] == "conversation.item.create"
    ]
    assert [second[i]["item"]["text"] for i in created] == ["I am Ann."]
    assert second.index(typed) > max(created)
    assert "replay_refused" in session.errors()


def test_a_refused_tool_call_is_not_replayed_with_its_result(monkeypatch):
    monkeypatch.setattr(rime, "RETRY_DELAYS_SECONDS", (0.01,))

    def replayed(server: MockPrism, session_id: str) -> list[str]:
        return [
            e["item"]["type"]
            for e in server.events
            if e["_session"] == session_id
            and e["type"] == "conversation.item.create"
        ]

    async def talk(session, server):
        session.run_tool = weather()
        await with_tool(session, server)
        await server.say(
            *answered("One moment.", 0.05, calls=[("c1", "get_weather")])
        )
        await server.until(lambda: server.of_type("conversation.item.create"))
        server.refused_items["get_weather"] = "invalid_item"
        await server.drop()
        await server.until(lambda: server.connections == 3)
        await server.until(lambda: replayed(server, "sess_3"))
        await asyncio.sleep(0.05)

    _, server = run(talk)
    assert "function_call" in replayed(server, "sess_2")
    third = replayed(server, "sess_3")
    assert third
    assert not {"function_call", "function_call_output"} & set(third)


def test_new_context_replaces_the_old_one_now_and_after_a_reconnect(
    monkeypatch,
):
    monkeypatch.setattr(rime, "RETRY_DELAYS_SECONDS", (0.01,))

    async def talk(session, server):
        await session.context(("user", "I am Ann."))
        await connected(session, server)
        await server.until(lambda: server.of_type("conversation.item.create"))
        await session.context(("user", "I am Bob."))
        await server.until(lambda: server.of_type("conversation.item.delete"))
        await server.drop()
        await server.until(
            lambda: [
                e
                for e in server.requests("user_text")
                if e["_session"] == "sess_2"
            ]
        )

    _, server = run(talk)
    [first, _] = server.of_type("conversation.item.create")[:2]
    [deleted] = server.of_type("conversation.item.delete")
    assert deleted["item_id"].startswith("item_")
    assert first["item"]["text"] == "I am Ann."
    second = [e for e in server.events if e["_session"] == "sess_2"]
    replayed = [
        e["item"]["text"]
        for e in second
        if e["type"] == "conversation.item.create"
    ]
    assert replayed == ["I am Bob."]


def test_the_caller_is_answered_after_a_reconnect_that_failed_first(
    monkeypatch,
):
    monkeypatch.setattr(rime, "RETRY_DELAYS_SECONDS", (0.01,))

    async def talk(session, server):
        await asked(session, server)
        await server.say(*answered("Once upon a time.", 1, end=False))
        await session.until(lambda: session.audio_bytes)
        server.refusals.append(503)
        await server.drop()
        await server.until(lambda: server.requests("proactive"), 1.5)

    _, server = run(talk)
    assert server.connections == 3
    [nudge] = server.requests("proactive")
    assert nudge["_session"] == "sess_3"
    assert "Continue" in nudge["response"]["prism_instruction"]


async def recovering(session: Session, server: MockPrism) -> str:
    """A reply cut off by a lost connection; the new one asks to go on."""
    await asked(session, server)
    await server.say(*answered("Once upon a time.", 1, end=False))
    await session.until(lambda: session.audio_bytes)
    await server.drop()
    await server.until(lambda: server.requests("proactive"), 1.5)
    return server.requests("proactive")[0]["event_id"]


def test_a_recovery_prism_never_took_is_asked_for_again(monkeypatch):
    monkeypatch.setattr(rime, "RETRY_DELAYS_SECONDS", (0.01,))

    async def talk(session, server):
        await recovering(session, server)
        await server.drop()
        await server.until(lambda: len(server.requests("proactive")) == 2, 1.5)

    _, server = run(talk)
    first, second = server.requests("proactive")
    assert (first["_session"], second["_session"]) == ("sess_2", "sess_3")
    assert "Continue" in second["response"]["prism_instruction"]


def test_caller_speech_stops_a_recovery_prism_had_not_started(monkeypatch):
    monkeypatch.setattr(rime, "RETRY_DELAYS_SECONDS", (0.01,))

    async def talk(session, server):
        request = await recovering(session, server)
        sent = session.audio_bytes
        await server.say(
            {"type": "input_audio_buffer.speech_started", "item_id": "u2"}
        )
        await server.say(
            *reply("r2", "Once upon a time.", 0.1, request=request)
        )
        await server.until(lambda: server.of_type("response.cancel"))
        await asyncio.sleep(0.1)
        assert session.audio_bytes == sent

    _, server = run(talk)
    [cancel] = server.of_type("response.cancel")
    assert cancel["response_id"] == "r2"


def test_a_session_prism_never_sets_up_is_replaced(monkeypatch):
    monkeypatch.setattr(rime, "RETRY_DELAYS_SECONDS", (0.01,))

    async def talk(session, server):
        server.manual.add("session.update")
        await server.until(lambda: server.connections == 2)

    session, _ = run(talk, startup_timeout=0.1)
    assert "setup_timeout" in session.errors()


def test_a_session_that_upgrades_and_says_nothing_is_replaced(monkeypatch):
    monkeypatch.setattr(rime, "RETRY_DELAYS_SECONDS", (0.01,))

    async def talk(session, server):
        await session.text("user", "Hi.")
        await server.until(lambda: server.requests("user_text"))

    session, server = run(
        talk, startup_timeout=0.2, setup=lambda s: setattr(s, "silent", 1)
    )
    assert server.connections == 2
    assert session.errors() == ["setup_timeout"]
    [typed] = server.requests("user_text")
    assert typed["_session"] == "sess_2"


def test_a_setup_that_cannot_be_sent_ends_the_session(monkeypatch):
    monkeypatch.setattr(rime, "RETRY_DELAYS_SECONDS", (0.01,))

    async def talk(session, server):
        await session.until(session.fatal)

    session, server = run(talk, prompt="x" * (1024 * 1024), retries=1)
    assert server.connections == 2
    assert set(session.errors()) == {"setup_not_sent", "unreachable"}


def test_a_quiet_session_is_kept_open(monkeypatch):
    monkeypatch.setattr(rime, "KEEPALIVE_SECONDS", 0.1)

    async def talk(session, server):
        await connected(session, server)
        await server.until(lambda: server.of_type("prism.conversation.get"))

    run(talk)


def test_a_session_prism_closed_for_quiet_reopens_when_the_caller_speaks():
    async def talk(session, server):
        await connected(session, server)
        await server.say({"type": "session.idle_timeout"})
        await server.drop()
        await session.hear(b"\0\0" * 1600)
        await asyncio.sleep(0.2)
        assert server.connections == 1
        await session.hear(b"\x00\x10" * 1600)
        await server.until(lambda: server.connections == 2)

    session, _ = run(talk)
    assert session.errors() == []


# ---------- errors and stopping ----------


def test_a_refusal_is_reported_and_the_session_goes_on():
    async def talk(session, server):
        await connected(session, server)
        await server.say_raw("not json")
        await server.say(refused("other", "item_not_found"))
        await session.until(session.errors)
        await server.say(*reply("r1", "Hello.", 0.05))
        await session.until(lambda: session.audio_bytes)

    session, server = run(talk)
    assert session.errors() == ["item_not_found"]
    assert session.fatal() == []
    assert "corr_1" in session.of("error")[0]["message"]
    assert "PRIVATE" not in json.dumps(session.data)
    assert server.connections == 1


def test_a_session_error_starts_a_new_conversation(monkeypatch):
    monkeypatch.setattr(rime, "RETRY_DELAYS_SECONDS", (0.01,))

    async def talk(session, server):
        await connected(session, server)
        await server.say(
            refused(None, "voice_activity_detection_failed", "session")
        )
        await server.until(lambda: server.connections == 2, 1.5)

    session, _ = run(talk)
    assert session.errors()[0] == "voice_activity_detection_failed"


def test_stopping_sends_the_last_audio_and_closes_the_conversation():
    async def leave(session, server):
        await connected(session, server)
        await session.hear(b"\x07\x00" * 100)
        await asyncio.sleep(0.02)

    _, server = run(leave)
    assert b"\x07\x00" * 100 in bytes(server.audio)
    deadline = time.monotonic() + 2
    while server.open_connections and time.monotonic() < deadline:
        time.sleep(0.01)
    assert server.open_connections == 0


# ---------- configuration ----------


@pytest.mark.parametrize(
    "endpoint",
    [
        "ws://prism.example/v1/realtime",
        "wss://user:password@prism.example/v1/realtime",
        "wss://prism.example/v1/realtime?key=1",
        "wss://prism.example:99999/v1/realtime",
    ],
)
def test_the_endpoint_must_be_secure_and_carry_no_credentials(endpoint):
    with pytest.raises(ValidationError):
        RimeRealtimeConfig(endpoint=endpoint)


def test_the_logged_config_hides_the_key():
    shown = RimeRealtimeConfig(api_key="Zk9").model_dump_json()
    assert "Zk9" not in shown
