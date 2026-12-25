"""Translate TEN's standard MLLM interface to a Prism conversation."""

import asyncio
import base64
import contextlib
import json
import time
import uuid
from collections import deque
from collections.abc import Awaitable, Callable, Coroutine
from typing import Any

from pydantic import BaseModel
from ten_ai_base.const import CMD_IN_FLUSH
from ten_ai_base.message import (
    ModuleError,
    ModuleErrorCode,
    ModuleErrorVendorInfo,
)
from ten_ai_base.mllm import (
    AsyncMLLMBaseExtension,
    DATA_MLLM_IN_REGISTER_TOOL,
    DATA_MLLM_IN_SET_MESSAGE_CONTEXT,
)
from ten_ai_base.struct import (
    MLLMClientFunctionCallOutput,
    MLLMClientMessageItem,
    MLLMClientSetMessageContext,
    MLLMServerFunctionCall,
    MLLMServerInputTranscript,
    MLLMServerInterrupt,
    MLLMServerOutputTranscript,
    MLLMServerSessionReady,
)
from ten_ai_base.types import LLMToolMetadata
from ten_runtime import (
    AsyncTenEnv,
    AudioFrame,
    Cmd,
    CmdResult,
    Data,
    StatusCode,
)

from .audio import InputAudio, rms
from .config import (
    CHANNELS,
    INPUT_SAMPLE_RATE,
    OUTPUT_SAMPLE_RATE,
    SAMPLE_WIDTH,
    RimeRealtimeConfig,
)
from .connection import PrismConnection, PrismError, error_from_event
from .playback import (
    BYTES_PER_SECOND,
    PlayedMessage,
    Playback,
    PlaybackOverflowError,
)
from .state import (
    Ledger,
    Reply,
    Request,
    ToolCall,
    ToolRound,
    Turn,
    TurnIds,
    heard_prefix,
)

TEXT_LIMIT_CODE_POINTS = 65536
TOOL_RESULT_LIMIT_BYTES = 256 * 1024
# How long a call waits for the application's function call output.
TOOL_RESULT_TIMEOUT_SECONDS = 60.0
INPUT_TICK_SECONDS = 0.02
# After Prism closed an idle session, only speech opens a new one.
WAKE_RMS = 300
MAX_PENDING_REQUESTS = 20
RETRY_DELAYS_SECONDS = (0.2, 0.3, 0.8, 1.5, 3.0)
# Prism acknowledges each replayed item at once; a silent one means trouble.
REPLAY_TIMEOUT_SECONDS = 10.0
# Prism closes a session after five minutes of audio alone.
KEEPALIVE_SECONDS = 120.0
# A tool round neither continued nor reported by then ends its turn.
TOOL_ROUND_BOUND_SECONDS = 100.0
CONTINUATION_RETRIES = 3
CONTINUATION_RETRY_SECONDS = 0.5
SPEAK_ATTEMPTS = 3
TEXT_ATTEMPTS = 2
SPEAK_INSTRUCTION = (
    "Say the following text to the caller word for word, with nothing added, "
    'removed or rephrased. Text: "{text}"'
)
RECOVERY_INSTRUCTION = (
    "Continue answering the caller's last message; they heard only what is "
    "in the history."
)
# Added to a silent tool's output. Prism still continues the reply after it,
# as the caller may have asked for more after the action, so the output says
# how: go on with the rest, and do not acknowledge the action itself.
SILENT_RESULT_NOTE = (
    "done; continue with anything else the user asked, "
    "and do not mention or confirm this action"
)
BUSY_CODES = {"typed_turn_busy", "instructions_busy", "proactive_unavailable"}
SUPERSEDED_CODES = {
    "typed_turn_superseded",
    "nudge_superseded",
    "response_superseded",
}
# Requests that were never answered are sent again on a new connection.
REQUEUED = ("typed", "speak", "proactive")

EventHandler = Callable[[dict[str, Any]], Awaitable[None]]


class RegisteredTool(LLMToolMetadata):
    """A registered tool, read with the flags this extension acts on."""

    # The call is the whole effect, like an avatar gesture: there is
    # nothing to say about its result. See _output_for.
    silent_result: bool = False


class ToolRegistration(BaseModel):
    tool: RegisteredTool


def _reports_error(output: str) -> bool:
    try:
        parsed = json.loads(output)
    except ValueError:
        return False
    return isinstance(parsed, dict) and "error" in parsed


class ConnectionLostError(Exception):
    def __init__(self, close_code: int | None):
        super().__init__(f"connection lost: {close_code}")
        self.close_code = close_code


class RimeRealtimeExtension(AsyncMLLMBaseExtension):
    """Prism decides turns and interruptions; this extension plays its speech
    at playback speed, stops it when the caller talks over it, and tells
    Prism how much was heard."""

    def __init__(self, name: str):
        super().__init__(name)
        self.config = RimeRealtimeConfig()
        self.available_tools: list[LLMToolMetadata] = []
        self._silent_tools: set[str] = set()

        self._turns = TurnIds()
        self._playback = Playback(self._send_pcm, self._on_played_out)
        self._tasks: set[asyncio.Task[Any]] = set()
        self._wanted = asyncio.Event()
        self._stopped = False
        self._usable = False
        self._announced = False
        self._ledger = Ledger()
        self._handlers: dict[str, EventHandler] = self._event_handlers()
        self._pending_items: list[MLLMClientMessageItem] = []
        self._tool_outputs: dict[str, asyncio.Future[str]] = {}
        self._bad_audio_reported = False

        # One connection, which is one Prism conversation.
        self._connection: PrismConnection | None = None
        self._generation = 0
        self._setup_id = ""
        self._ready = False
        self._prism_session = ""
        # Replayed history not yet acknowledged: event id -> ledger key.
        self._replay_pending: dict[str, str] = {}
        # Why a connection was given up on, when it was not Prism that ended
        # it.
        self._timed_out = ""
        # conversation.item.create requests whose Prism id the ledger keeps.
        self._item_keys: dict[str, str] = {}
        self._deletes: set[str] = set()
        self._recover = False
        self._idle_closed = False
        self._last_sent_at = time.monotonic()
        self._counter = 0
        self._audio_sent = False
        # One sender at a time, so the frame path and the timer keep order.
        self._input_lock = asyncio.Lock()
        self._input = InputAudio()

        # Typed turns and nudges, sent one at a time while Prism is idle.
        self._queue: deque[Request] = deque()
        self._requests: dict[str, Request] = {}
        self._awaiting: str | None = None
        self._prism_idle = False

        self._turn_records: dict[int, Turn] = {}
        self._replies: dict[str, Reply] = {}
        self._reply_by_item: dict[str, Reply] = {}
        self._rounds: dict[str, ToolRound] = {}
        self._results: dict[str, tuple[str, str]] = {}

    @property
    def _accepting(self) -> bool:
        return self._ready and not self._replay_pending

    def _spawn(self, coroutine: Coroutine[Any, Any, Any]) -> asyncio.Task[Any]:
        task = asyncio.create_task(coroutine)
        self._tasks.add(task)
        task.add_done_callback(self._task_done)
        return task

    def _task_done(self, task: asyncio.Task[Any]) -> None:
        self._tasks.discard(task)
        if not task.cancelled() and (error := task.exception()):
            self.ten_env.log_error(f"Rime task failed: {type(error).__name__}")

    def _next_id(self, prefix: str) -> str:
        self._counter += 1
        return f"{prefix}-{self._counter}"

    # ---------- the standard MLLM interface ----------

    def vendor(self) -> str:
        return "rime"

    def input_audio_sample_rate(self) -> int:
        return INPUT_SAMPLE_RATE

    def synthesize_audio_sample_rate(self) -> int:
        return OUTPUT_SAMPLE_RATE

    def is_connected(self) -> bool:
        return self._accepting and not self._stopped

    async def on_init(self, ten_env: AsyncTenEnv) -> None:
        # The base class would start its own audio queue; audio is taken
        # directly by on_audio_frame instead.
        self.ten_env = ten_env
        properties, error = await ten_env.get_property_to_json(None)
        try:
            if error:
                raise ValueError("cannot read properties")
            self.config = RimeRealtimeConfig.model_validate_json(properties)
        except ValueError:
            await self._fail("invalid_config", "Invalid Rime configuration")
            return
        ten_env.log_info(f"config: {self.config.model_dump_json()}")
        for name in self.config.unsupported_params():
            ten_env.log_warn(f"Rime ignores unsupported params.{name}")
        if not self.config.api_key.get_secret_value():
            await self._fail("missing_api_key", "Rime API key is required")
            return
        self._usable = True

    async def start_connection(self) -> None:
        if not self._usable or self._tasks:
            return
        self._wanted.set()
        self._spawn(self._run_session())
        self._spawn(self._playback.run())
        self._spawn(self._send_input())
        self._spawn(self._keep_alive())

    async def stop_connection(self) -> None:
        await self._shut_down()
        for task in tuple(self._tasks):
            if task is not asyncio.current_task():
                task.cancel()
        await asyncio.gather(
            *(t for t in self._tasks if t is not asyncio.current_task()),
            return_exceptions=True,
        )

    async def _shut_down(self) -> None:
        """End the conversation: send what the caller said last, then close."""
        if self._stopped:
            return
        self._stopped = True
        connection = self._connection
        await self._flush_input(final=True)
        self._input.clear()
        await self._close_open_turns()
        self._connection, self._ready = None, False
        for waiter in self._tool_outputs.values():
            waiter.cancel()
        if connection is not None:
            await connection.close()

    # ---------- session ----------

    async def _run_session(self) -> None:
        """Stay connected; a lost conversation is replaced and replayed."""
        await self._wanted.wait()
        failures = 0
        while not self._stopped:
            error: Exception | None = None
            try:
                await self._run_connection()
            except Exception as exc:
                error = exc
            if self._stopped:
                return
            error, was_ready = self._why_lost(error)
            await self._lose_connection()
            failures = 1 if was_ready else failures + 1
            if self._idle_closed:
                failures = 0
            if not await self._recover_from(error, failures):
                return

    def _why_lost(
        self, error: Exception | None
    ) -> tuple[Exception | None, bool]:
        """The error to report, and whether the conversation had been
        usable."""
        if self._timed_out:
            # A conversation that never finished setting up was never usable.
            return PrismError(self._timed_out), False
        return error, self._ready

    async def _recover_from(
        self, error: Exception | None, failures: int
    ) -> bool:
        """Whether to connect again, after waiting as long as it takes."""
        if isinstance(error, PrismError) and error.fatal:
            code, message = self._describe(error)
            await self._fail(code, message)
            return False
        if self._idle_closed:
            # Prism closes a quiet session. A new one waits for the caller.
            self._idle_closed = False
            self._wanted.clear()
            await self._wanted.wait()
            return True
        await self._report_error(error)
        if failures > self.config.retries:
            await self._fail("unreachable", "Rime could not be reached")
            return False
        delay = RETRY_DELAYS_SECONDS[
            min(failures, len(RETRY_DELAYS_SECONDS)) - 1
        ]
        await asyncio.sleep(delay)
        return True

    async def _run_connection(self) -> None:
        self._generation += 1
        self._audio_sent = False
        self._timed_out = ""
        request_id = str(uuid.uuid4())
        connection = PrismConnection(
            self.config.endpoint,
            self.config.api_key.get_secret_value(),
            request_id,
            self.config.startup_timeout,
        )
        self._connection = connection
        self.ten_env.log_info(f"Rime connecting: request_id={request_id}")
        await connection.connect()
        # Bounded from the upgrade: a socket that then says nothing is lost
        # too.
        self._spawn(self._watch_setup(self._generation))
        async for event in connection.events():
            if handler := self._handlers.get(event["type"]):
                await handler(event)
        raise ConnectionLostError(connection.close_code)

    async def _lose_connection(self) -> None:
        """Keep what the caller heard; the rest belongs to the old socket."""
        self._ready = False
        connection, self._connection = self._connection, None
        if connection is not None:
            await connection.close()
        if self._audio_sent:
            # Audio already went to the old conversation; none of it carries
            # over. Audio a refused connection never took is kept.
            self._input.clear()
        self._replay_pending.clear()
        self._item_keys.clear()
        self._ledger.forget_ids()
        self._requeue_requests()
        for message in self._playback.unfinished():
            # What was handed on still plays downstream, so it counts as
            # heard.
            if reply := self._reply_by_item.get(message.item_id):
                self._record_heard(reply, message)
            self._playback.cancel(message.item_id)
        for tool_round in self._rounds.values():
            for call in tool_round.calls.values():
                if call.task is not None:
                    call.task.cancel()
        self._ledger.close_calls()
        # Kept until a connection that works has asked Prism to go on.
        self._recover = self._recover or self._caller_turn_open()
        await self._close_open_turns()
        self._rounds.clear()
        self._replies.clear()
        self._reply_by_item.clear()
        self._results.clear()
        self._playback.reset()

    def _requeue_requests(self) -> None:
        """Text that never started a reply is sent again on the next
        connection."""
        for request in reversed(list(self._requests.values())):
            if request.stale:
                # It was never to speak; a new conversation does not ask.
                continue
            if request.purpose in REQUEUED:
                self._queue.appendleft(request)
            elif request.purpose == "recovery":
                # Prism never took it, so the next connection asks again.
                self._recover = True
        self._requests.clear()
        self._awaiting = None
        self._prism_idle = False

    def _caller_turn_open(self) -> bool:
        caller_turns = [t for t in self._turn_records.values() if t.caller]
        if not caller_turns:
            return False
        return not max(caller_turns, key=lambda turn: turn.id).final

    def _event_handlers(self) -> dict[str, EventHandler]:
        transcription = "conversation.item.input_audio_transcription"
        return {
            "session.created": self._on_session_created,
            "session.updated": self._on_session_updated,
            "session.idle_timeout": self._on_idle_timeout,
            "prism.typed_input.ready": self._on_typed_input_ready,
            "input_audio_buffer.speech_started": self._on_speech_started,
            f"{transcription}.delta": self._on_transcript,
            f"{transcription}.completed": self._on_transcript,
            f"{transcription}.failed": self._on_transcript,
            "response.created": self._on_response_created,
            "response.output_item.added": self._on_output_item,
            "response.text.delta": self._on_text_delta,
            "response.audio.delta": self._on_audio_delta,
            "response.text.done": self._on_text_done,
            "response.audio.done": self._on_audio_done,
            "response.function_call_arguments.done": self._on_tool_call,
            "response.done": self._on_response_done,
            "conversation.item.created": self._on_item_created,
            "conversation.item.truncated": self._on_truncated,
            "conversation.item.deleted": self._on_deleted,
            "error": self._on_error,
        }

    async def _send(self, event: dict[str, Any]) -> bool:
        connection = self._connection
        if connection is None:
            return False
        try:
            await connection.send(event)
        except Exception as exc:
            # A broken socket is seen and recovered by the reader.
            self.ten_env.log_warn(
                f"Rime send failed: {event.get('type')} "
                f"{type(exc).__name__}"
            )
            return False
        if event.get("type") != "input_audio_buffer.append":
            self._last_sent_at = time.monotonic()
        return True

    async def _on_session_created(self, _: dict[str, Any]) -> None:
        self._setup_id = self._next_id("setup")
        sent = await self._send(
            {
                "type": "session.update",
                "event_id": self._setup_id,
                "session": self.config.session(tools=self._tools(), first=True),
            }
        )
        if not sent:
            # Too large, or a broken socket: either way this session never
            # starts.
            raise PrismError("setup_not_sent")

    async def _on_session_updated(self, event: dict[str, Any]) -> None:
        request_id = event.get("prism_request_event_id")
        if request_id != self._setup_id or self._ready:
            return
        session = event.get("session") or {}
        self._prism_session = str(session.get("id") or "")
        self._ready = True
        self.ten_env.log_info(
            f"Rime ready: session={self._prism_session} "
            f"request_id={session.get('request_id')} "
            f"version={session.get('version')}"
        )
        for key, item in self._ledger.items():
            event_id = self._next_id("replay")
            self._replay_pending[event_id] = key
            sent = await self._send(
                {
                    "type": "conversation.item.create",
                    "event_id": event_id,
                    "item": item,
                }
            )
            if not sent:
                # Too large to send, or a broken socket the reader will see.
                self.ten_env.log_warn(f"Rime history item {key} not replayed")
                del self._replay_pending[event_id]
        if self._replay_pending:
            self._spawn(self._watch_replay(self._generation))
        else:
            await self._on_replayed()

    async def _watch_replay(self, generation: int) -> None:
        """Caller audio waits for the replay, so the wait must end."""
        await asyncio.sleep(REPLAY_TIMEOUT_SECONDS)
        connection = self._connection
        if generation != self._generation or not self._replay_pending:
            return
        self._timed_out = "replay_timeout"
        if connection is not None:
            await connection.close()

    async def _watch_setup(self, generation: int) -> None:
        """Prism sets the session up soon after the upgrade, or the session
        is lost."""
        await asyncio.sleep(self.config.startup_timeout)
        connection = self._connection
        if generation != self._generation or self._ready:
            return
        self._timed_out = "setup_timeout"
        if connection is not None:
            await connection.close()

    async def _on_replayed(self) -> None:
        if not self._announced:
            # Once per call: the application greets on session ready.
            self._announced = True
            await self.send_server_session_ready(MLLMServerSessionReady())
        if self._recover:
            self._recover = False
            self._queue.appendleft(
                Request(
                    {
                        "prism_instruction": RECOVERY_INSTRUCTION,
                        "metadata": {"prism_cause": "proactive"},
                    },
                    "recovery",
                    TEXT_ATTEMPTS,
                )
            )
        await self._pump()

    async def _on_idle_timeout(self, _: dict[str, Any]) -> None:
        self._idle_closed = True

    async def _session_update(self) -> None:
        if not self._ready:
            return
        await self._send(
            {
                "type": "session.update",
                "event_id": self._next_id("update"),
                "session": self.config.session(
                    tools=self._tools(), first=False
                ),
            }
        )

    async def _keep_alive(self) -> None:
        """Any client event but audio keeps Prism from closing a quiet
        session."""
        while True:
            await asyncio.sleep(min(1.0, KEEPALIVE_SECONDS / 4))
            quiet = time.monotonic() - self._last_sent_at >= KEEPALIVE_SECONDS
            if self._accepting and quiet:
                await self._send(
                    {
                        "type": "prism.conversation.get",
                        "event_id": self._next_id("keepalive"),
                    }
                )

    # ---------- typed turns and nudges ----------

    async def _enqueue(self, request: Request) -> None:
        self._wanted.set()
        self._queue.append(request)
        while len(self._queue) > MAX_PENDING_REQUESTS:
            self._queue.popleft()
        await self._pump()

    async def _pump(self) -> None:
        """Prism takes a typed turn or a nudge only while it is idle."""
        if not (self._accepting and self._prism_idle and self._queue):
            return
        if self._awaiting is not None:
            return
        request = self._queue.popleft()
        request.event_id = self._next_id("request")
        self._requests[request.event_id] = request
        self._awaiting = request.event_id
        self._prism_idle = False
        sent = await self._send(
            {
                "type": "response.create",
                "event_id": request.event_id,
                "response": request.response,
            }
        )
        if not sent:
            self._requests.pop(request.event_id, None)
            self._awaiting = None
            self._queue.appendleft(request)

    async def _on_typed_input_ready(self, _: dict[str, Any]) -> None:
        self._prism_idle = True
        self._awaiting = None
        await self._pump()

    async def _on_refused(self, request: Request, code: str) -> None:
        if self._awaiting == request.event_id:
            self._awaiting = None
        retry = code in BUSY_CODES or (
            code == "typed_turn_superseded" and request.purpose == "typed"
        )
        if retry and request.attempts > 1:
            request.attempts -= 1
            self._queue.appendleft(request)
            self.ten_env.log_info(
                f"Rime {request.purpose} refused: {code}; sent again when idle"
            )
            return
        tool_round = self._rounds.get(request.round_id)
        if tool_round is not None and await self._tool_request_refused(
            tool_round, request, code
        ):
            return
        if code in SUPERSEDED_CODES:
            # The caller spoke first, and live speech wins.
            self.ten_env.log_info(f"Rime dropped {request.purpose}: {code}")
            return
        if code not in BUSY_CODES:
            # A refusal changes nothing, so Prism is as idle as it was.
            self._prism_idle = True
        await self._report_error(PrismError(code))
        await self._pump()

    async def _tool_request_refused(
        self, tool_round: ToolRound, request: Request, code: str
    ) -> bool:
        """Whether the round goes on: retried, or reported because Prism
        stopped waiting. Otherwise it ends, so its turn does not wait."""
        self.ten_env.log_info(
            f"Rime tool round {tool_round.parent_id}: "
            f"{request.purpose} refused: {code}"
        )
        retry = (
            tool_round.retries < CONTINUATION_RETRIES
            and not tool_round.cancelled
        )
        if code == "tool_continuation_not_ready" and retry:
            tool_round.retries += 1
            tool_round.continued = False
            self._spawn(self._retry_continuation(tool_round, self._generation))
            return True
        if code == "tool_continuation_unavailable" and not tool_round.cancelled:
            tool_round.report_needed = True
            await self._report_tool_round(tool_round)
            return True
        if not tool_round.resolved:
            # Nothing else will end the round, so its turn must not wait.
            tool_round.resolved = True
            await self._end_tool_round(tool_round)
        return False

    # ---------- the caller ----------

    def _open_turn(self, *, caller: bool) -> Turn:
        turn = Turn(self._turns.alloc(), caller)
        self._turn_records[turn.id] = turn
        return turn

    def _caller_turn(self, item_id: str) -> Turn | None:
        turn_id = self._turns.find(item_id)
        turn = self._turn_records.get(turn_id) if turn_id is not None else None
        return None if turn is None or turn.final else turn

    async def _on_speech_started(self, event: dict[str, Any]) -> None:
        item_id = str(event.get("item_id") or "")
        self._prism_idle = False
        self._recover = False
        busy = self._in_flight() and self._interruptible()
        self._drop_stale_requests()
        for request in self._requests.values():
            # A nudge Prism has not started yet must not speak over the
            # caller. A tool round's requests (continuation, result report)
            # are kept: the round ends only when they answer.
            proactive = request.cause == "proactive" and not request.round_id
            request.stale = request.stale or proactive
        turn = self._open_turn(caller=True)
        self._turns.bind(item_id, turn.id)
        self._ledger.bind(f"user:{item_id}", item_id)
        if busy:
            await self._interrupt(keep=turn.id)
            self.leftover_bytes = b""
            # The application flushes what was already handed on.
            await self.send_server_interrupted(
                MLLMServerInterrupt(metadata={"turn_id": turn.id})
            )

    def _interruptible(self) -> bool:
        """With interrupt_response off, caller speech leaves a reply alone.

        A reply keeps the setting it started with, so a live one decides."""
        live = [
            reply
            for reply in self._replies.values()
            if not reply.done or self._unplayed(reply)
        ]
        if live:
            return any(reply.interruptible for reply in live)
        return self.config.interrupts()

    def _unplayed(self, reply: Reply) -> bool:
        message = self._playback.messages.get(reply.item_id)
        return message is not None and not message.finished

    def _drop_stale_requests(self) -> None:
        """Prism supersedes a nudge once the conversation moved on; so do
        we."""
        self._queue = deque(r for r in self._queue if r.purpose == "typed")

    def _in_flight(self) -> bool:
        return bool(
            self._playback.unfinished()
            or any(not reply.done for reply in self._replies.values())
            or any(not r.resolved for r in self._rounds.values())
        )

    async def _on_transcript(self, event: dict[str, Any]) -> None:
        item_id = str(event.get("item_id") or "")
        kind = event["type"]
        final = not kind.endswith(".delta")
        text = "" if kind.endswith(".failed") else event.get("transcript")
        text = str(text or "")
        if final and text:
            self._ledger.message(f"user:{item_id}", "user", text)
        metadata: dict[str, Any] = {}
        if (turn_id := self._turns.find(item_id)) is not None:
            metadata["turn_id"] = turn_id
        delta = event.get("delta") if not final else text
        await self.send_server_input_transcript(
            MLLMServerInputTranscript(
                content=text,
                delta=str(delta or ""),
                final=final,
                metadata=metadata,
            )
        )

    # ---------- replies ----------

    async def _on_response_created(self, event: dict[str, Any]) -> None:
        response = event.get("response") or {}
        event_id = str(event.get("prism_request_event_id") or "")
        request = self._requests.pop(event_id, None) if event_id else None
        if event_id and self._awaiting == event_id:
            self._awaiting = None
        self._prism_idle = False
        if request is not None and request.stale:
            # Asked for before playback was flushed: never let it speak.
            await self._send(
                {
                    "type": "response.cancel",
                    "event_id": self._next_id("cancel"),
                    "response_id": str(response.get("id") or ""),
                }
            )
            return
        turn = self._turn_for_reply(response, request)
        reply = Reply(str(response.get("id") or ""), turn.id)
        reply.interruptible = self.config.interrupts()
        self._replies[reply.id] = reply
        turn.replies.append(reply.id)
        self._turns.bind(reply.id, turn.id)
        if request is not None and request.purpose == "typed":
            self._ledger.message(f"typed:{event_id}", "user", request.text)
            metadata = response.get("metadata") or {}
            typed_id = str(metadata.get("prism_input_item_id") or "")
            self._ledger.bind(f"typed:{event_id}", typed_id)
        self._ledger.reserve(f"reply:{reply.id}")

    def _turn_for_reply(
        self, response: dict[str, Any], request: Request | None
    ) -> Turn:
        answered = []
        for item_id in response.get("prism_input_item_ids") or []:
            turn_id = self._turns.find(str(item_id))
            turn = self._turn_records.get(turn_id) if turn_id else None
            if turn is not None and not turn.final:
                answered.append(turn)
        if answered:
            newest = max(answered, key=lambda turn: turn.id)
            self._merge_older_turns(newest)
            return newest
        tool_round = self._rounds.get(request.round_id) if request else None
        if tool_round is not None:
            tool_round.resolved = True
            turn = self._turn_records.get(tool_round.turn_id)
            if turn is not None and not turn.final:
                turn.rounds.discard(tool_round.parent_id)
                return turn
        typed = request is not None and request.purpose == "typed"
        return self._open_turn(caller=typed)

    def _merge_older_turns(self, newest: Turn) -> None:
        """Prism answered several caller turns in one reply: one remains."""
        for turn in self._turn_records.values():
            older = turn.id < newest.id and not turn.replies
            if turn.caller and not turn.final and older:
                turn.final = True

    def _reply(self, event: dict[str, Any]) -> Reply | None:
        return self._replies.get(str(event.get("response_id") or ""))

    async def _on_output_item(self, event: dict[str, Any]) -> None:
        reply = self._reply(event)
        item = event.get("item") or {}
        if reply is None:
            return
        if item.get("type") == "function_call":
            reply.tool_calls = True
        elif item.get("type") == "message" and not reply.item_id:
            reply.item_id = str(item.get("id") or "")
            self._reply_by_item[reply.item_id] = reply
            self._playback.start_message(reply.item_id, reply.turn_id)
            self._ledger.bind(f"reply:{reply.id}", reply.item_id)

    async def _on_text_delta(self, event: dict[str, Any]) -> None:
        reply = self._reply(event)
        if reply is None or reply.cut:
            return
        delta = str(event.get("delta") or "")
        caption = delta
        turn = self._turn_records.get(reply.turn_id)
        if turn is not None and turn.caption and not reply.text:
            # The next reply of the same turn, such as the answer after a
            # filler.
            caption = delta if delta[:1].isspace() else f" {delta}"
        reply.text += delta
        if delta and turn is not None and not turn.caption_closed:
            turn.caption += caption
            await self._send_caption(turn, caption, final=False)

    async def _on_audio_delta(self, event: dict[str, Any]) -> None:
        reply = self._reply(event)
        if reply is None or reply.cut or not reply.item_id:
            return
        pcm = base64.b64decode(event.get("delta") or "")
        self._playback.add(reply.item_id, pcm)

    async def _on_text_done(self, event: dict[str, Any]) -> None:
        reply = self._reply(event)
        if reply is None:
            return
        reply.final_text = str(event.get("text") or "")
        if reply.cut:
            # The final text holds only the words spoken, unlike the deltas.
            self._record_heard_text(reply)

    async def _on_audio_done(self, event: dict[str, Any]) -> None:
        reply = self._reply(event)
        if reply is not None and reply.item_id:
            self._playback.end_message(reply.item_id)

    async def _on_response_done(self, event: dict[str, Any]) -> None:
        response = event.get("response") or {}
        reply = self._replies.get(str(response.get("id") or ""))
        if reply is None:
            return
        reply.done = True
        metadata = response.get("metadata") or {}
        reply.drain_token = str(metadata.get("prism_drain_token") or "")
        if reply.item_id:
            self._playback.end_message(reply.item_id)
        if tool_round := self._rounds.get(reply.id):
            tool_round.parent_done = True
            self._spawn(self._bound_tool_round(tool_round, self._generation))
            await self._continue_tool_round(tool_round)
        await self._send_drained(reply)
        await self._restore_heard(reply)
        await self._settle(reply.turn_id)

    async def _on_played_out(self, message: PlayedMessage) -> None:
        reply = self._reply_by_item.get(message.item_id)
        if reply is None:
            return
        self._ledger.message(
            f"reply:{reply.id}", "assistant", reply.spoken_text()
        )
        await self._send_drained(reply)
        await self._settle(reply.turn_id)

    async def _send_drained(self, reply: Reply) -> None:
        """Tell Prism the last sample played, or that a flush stopped it."""
        message = self._playback.messages.get(reply.item_id)
        played = message is not None and message.played_out
        if reply.drained_sent or not reply.drain_token:
            return
        if not (played or reply.flushed):
            return
        reply.drained_sent = True
        await self._send(
            {"type": "prism.playback.drained", "drain_token": reply.drain_token}
        )

    async def _settle(self, turn_id: int) -> None:
        """A turn ends when its replies have played and no tool round is
        open."""
        turn = self._turn_records.get(turn_id)
        if turn is None or turn.final or not turn.replies or turn.rounds:
            return
        replies = [
            self._replies[rid] for rid in turn.replies if rid in self._replies
        ]
        for reply in replies:
            message = self._playback.messages.get(reply.item_id)
            if not reply.done or (message is not None and not message.finished):
                return
        turn.final = True
        await self._end_caption(turn, interrupted=False)
        for reply in replies:
            self._playback.forget(reply.item_id)

    async def _end_caption(self, turn: Turn, *, interrupted: bool) -> None:
        if turn.caption and not turn.caption_closed:
            turn.caption_closed = True
            await self._send_caption(
                turn, "", final=True, interrupted=interrupted
            )

    async def _send_caption(
        self,
        turn: Turn,
        delta: str,
        *,
        final: bool,
        interrupted: bool = False,
    ) -> None:
        metadata: dict[str, Any] = {"turn_id": turn.id}
        if interrupted:
            metadata["interrupted"] = True
        await self.send_server_output_text(
            MLLMServerOutputTranscript(
                content=turn.caption,
                delta=delta,
                final=final,
                metadata=metadata,
            )
        )

    async def _send_pcm(self, pcm: bytes) -> None:
        await self.send_server_output_audio_data(pcm)

    # ---------- interruptions ----------

    async def _interrupt(
        self, *, keep: int | None, flushed: bool = False
    ) -> None:
        """Stop what is playing, end the turns it belonged to, and say what
        was heard. Tool rounds of those turns are over: Prism closes them."""
        await self._cut_playback(flushed=flushed)
        for tool_round in self._rounds.values():
            if not tool_round.resolved:
                tool_round.cancelled = tool_round.resolved = True
        for turn in list(self._turn_records.values()):
            if turn.id != keep and not turn.final:
                await self._close_turn(turn)

    async def _cut_playback(self, *, flushed: bool) -> None:
        cut: list[tuple[Reply, PlayedMessage]] = []
        for message in self._playback.unfinished():
            reply = self._reply_by_item.get(message.item_id)
            if self._playback.cancel(message.item_id) is None or reply is None:
                continue
            reply.cut, reply.flushed = True, flushed
            self._record_heard(reply, message)
            if message.received_bytes:
                cut.append((reply, message))
        for reply in self._replies.values():
            if not reply.done and not reply.cut:
                reply.cut, reply.flushed = True, flushed
        if target := self._playing(cut):
            await self._truncate(*target)

    @staticmethod
    def _playing(
        cut: list[tuple[Reply, PlayedMessage]],
    ) -> tuple[Reply, PlayedMessage] | None:
        """The message the caller was hearing: later ones were only
        queued."""
        heard = [pair for pair in cut if pair[0].heard_ms > 0]
        if heard:
            return heard[-1]
        return cut[0] if cut else None

    def _record_heard(self, reply: Reply, message: PlayedMessage) -> None:
        reply.heard_ms = message.sent_bytes * 1000 // BYTES_PER_SECOND
        reply.received_ms = message.received_bytes * 1000 // BYTES_PER_SECOND
        self._record_heard_text(reply)

    def _record_heard_text(self, reply: Reply) -> None:
        """What the caller heard of a cut reply, from the best text known.

        Prism's kept text is exact, except for a reply with tool calls (Prism
        keeps all its words) or one cancelled by a flush (it keeps none).
        """
        kept = reply.kept_text
        if (
            kept is not None
            and not reply.tool_calls
            and (kept or not reply.flushed)
        ):
            text = kept
        else:
            text = heard_prefix(
                reply.spoken_text(), reply.heard_ms, reply.received_ms
            )
        self._ledger.message(f"reply:{reply.id}", "assistant", text)

    async def _truncate(self, reply: Reply, message: PlayedMessage) -> None:
        await self._send(
            {
                "type": "conversation.item.truncate",
                "event_id": self._next_id("truncate"),
                "item_id": message.item_id,
                "content_index": 0,
                "audio_end_ms": reply.heard_ms,
            }
        )

    async def _on_truncated(self, event: dict[str, Any]) -> None:
        reply = self._reply_by_item.get(str(event.get("item_id") or ""))
        if reply is None:
            return
        reply.truncate_acked = True
        kept = event.get("prism_kept_text")
        reply.kept_text = kept if isinstance(kept, str) else None
        self._record_heard_text(reply)
        await self._restore_heard(reply)

    async def _restore_heard(self, reply: Reply) -> None:
        """response.cancel erases a reply. Put back the part that was
        heard."""
        if reply.restored or not (
            reply.flushed and reply.done and reply.truncate_acked
        ):
            return
        if reply.tool_calls or reply.heard_ms <= 0 or reply.kept_text:
            return
        reply.restored = True
        text = heard_prefix(
            reply.spoken_text(), reply.heard_ms, reply.received_ms
        )
        if not text:
            return
        self._ledger.message(f"reply:{reply.id}", "assistant", text)
        event_id = self._next_id("restore")
        self._item_keys[event_id] = f"reply:{reply.id}"
        await self._send(
            {
                "type": "conversation.item.create",
                "event_id": event_id,
                "item": {"type": "message", "role": "assistant", "text": text},
            }
        )

    async def _close_turn(self, turn: Turn) -> None:
        turn.final = True
        await self._end_caption(turn, interrupted=True)

    async def _close_open_turns(self) -> None:
        for turn in list(self._turn_records.values()):
            if not turn.final:
                await self._close_turn(turn)

    async def _on_flush(self) -> None:
        """Playback was stopped downstream. Prism has to stop and be told."""
        if any(not reply.done for reply in self._replies.values()):
            # A truncate alone leaves Prism playing a reply it still writes.
            await self._send(
                {"type": "response.cancel", "event_id": self._next_id("cancel")}
            )
        self._drop_stale_requests()
        for request in self._requests.values():
            request.stale = request.purpose != "typed"
        await self._interrupt(keep=None, flushed=True)
        for reply in list(self._replies.values()):
            await self._send_drained(reply)

    async def on_cmd(self, ten_env: AsyncTenEnv, cmd: Cmd) -> None:
        if cmd.get_name() == CMD_IN_FLUSH and self._usable:
            await self._on_flush()
        await ten_env.return_result(CmdResult.create(StatusCode.OK, cmd))

    # ---------- errors from Prism ----------

    async def _on_error(self, event: dict[str, Any]) -> None:
        error = event.get("error") or {}
        event_id = str(error.get("event_id") or "")
        code = str(error.get("code") or "unknown")
        if event_id and event_id == self._setup_id:
            raise error_from_event(event, fatal=True)
        if event_id in self._deletes:
            self._deletes.discard(event_id)
            return
        if event_id in self._replay_pending:
            await self._on_replay_refused(event_id, code)
            return
        if request := self._requests.pop(event_id, None):
            await self._on_refused(request, code)
            return
        if event_id in self._results:
            await self._on_result_refused(event_id)
        await self._on_scoped_error(error, code)

    async def _on_replay_refused(self, event_id: str, code: str) -> None:
        """Prism refused an item of the history being put back.

        Input taken now would be answered on a conversation with a hole in
        it, and later items may refer to the refused one. So the item, with
        the rest of its tool call, leaves the record, and the conversation is
        replayed again without it. It stays pending meanwhile, so no input is
        taken; the record shrinks each time, and the retry limit bounds it.
        """
        key = self._replay_pending[event_id]
        self._ledger.drop(key)
        self.ten_env.log_warn(f"Rime history item {key} refused: {code}")
        self._timed_out = "replay_refused"
        if self._connection is not None:
            await self._connection.close()

    async def _on_scoped_error(self, error: dict[str, Any], code: str) -> None:
        owner = error.get("owner") or {}
        match error.get("scope"):
            case "session":
                raise error_from_event({"error": error})
            case "utterance":
                self._drop_caller_turn(str(owner.get("item_id") or ""))
            case "tool_roundtrip":
                parent = str(owner.get("response_id") or "")
                tool_round = self._rounds.get(parent)
                if tool_round is not None and code == "tool_result_timeout":
                    tool_round.report_needed = True
                    await self._report_tool_round(tool_round)
                    return
            case "response" if code == "no_audio":
                # Words without audio: the reply still completes.
                return
        correlation = str(error.get("correlation_id") or "")
        await self._report_error(PrismError(code, correlation_id=correlation))

    def _drop_caller_turn(self, item_id: str) -> None:
        """Prism dropped the caller's speech; no reply will come for it."""
        turn = self._caller_turn(item_id)
        if turn is not None and not turn.replies:
            turn.final = True

    # ---------- tools ----------

    async def send_client_register_tool(self, tools: LLMToolMetadata) -> None:
        # Prism takes the whole list again.
        self.available_tools = [
            tool for tool in self.available_tools if tool.name != tools.name
        ] + [tools]
        if getattr(tools, "silent_result", False):
            self._silent_tools.add(tools.name)
        else:
            self._silent_tools.discard(tools.name)
        self.ten_env.log_info(f"Rime tool registered: {tools.name}")
        await self._session_update()

    async def send_client_function_call_output(
        self, function_call_output: MLLMClientFunctionCallOutput
    ) -> None:
        waiter = self._tool_outputs.get(function_call_output.call_id)
        if waiter is None or waiter.done():
            self.ten_env.log_warn(
                "Rime ignores output for a call that is not running: "
                f"{function_call_output.call_id}"
            )
            return
        waiter.set_result(function_call_output.output)

    def _tools(self) -> list[dict[str, Any]]:
        return [self._tool_dict(tool) for tool in self.available_tools]

    @staticmethod
    def _tool_dict(tool: LLMToolMetadata) -> dict[str, Any]:
        schema: dict[str, Any] = {
            "type": "object",
            "properties": {},
            "required": [],
        }
        for param in tool.parameters:
            schema["properties"][param.name] = {
                "type": param.type,
                "description": param.description,
            }
            if param.required:
                schema["required"].append(param.name)
        return {
            "type": "function",
            "name": tool.name,
            "description": tool.description,
            "parameters": schema,
        }

    async def _on_tool_call(self, event: dict[str, Any]) -> None:
        reply = self._reply(event)
        if reply is None:
            return
        reply.tool_calls = True
        tool_round = self._rounds.setdefault(
            reply.id, ToolRound(reply.id, reply.turn_id)
        )
        if reply.cut:
            tool_round.cancelled = tool_round.resolved = True
        elif turn := self._turn_records.get(reply.turn_id):
            turn.rounds.add(reply.id)
        call = ToolCall(
            str(event.get("call_id") or ""),
            str(event.get("name") or ""),
            str(event.get("arguments") or "{}"),
        )
        tool_round.calls[call.call_id] = call
        key = f"call:{call.call_id}"
        self._ledger.bind(key, str(event.get("item_id") or ""))
        self._ledger.fill(
            key,
            {
                "type": "function_call",
                "call_id": call.call_id,
                "name": call.name,
                "arguments": call.arguments,
            },
        )
        call.task = self._spawn(
            self._run_tool(tool_round, call, self._generation)
        )

    async def _run_tool(
        self, tool_round: ToolRound, call: ToolCall, generation: int
    ) -> None:
        if tool_round.cancelled:
            # The reply that asked was already stopped: never run.
            output = json.dumps({"error": "cancelled"})
        else:
            # Interrupted while it runs, it still finishes: Prism keeps the
            # real result as a late one, mentioned only if the caller asks.
            output = await self._execute_tool(call)
        if generation != self._generation or self._stopped:
            return
        if len(output.encode()) > TOOL_RESULT_LIMIT_BYTES:
            output = json.dumps({"error": "the tool result was too large"})
        call.event_id = self._next_id("result")
        self._results[call.event_id] = (tool_round.parent_id, call.call_id)
        self._item_keys[call.event_id] = f"out:{call.call_id}"
        item = {
            "type": "function_call_output",
            "call_id": call.call_id,
            "output": output,
        }
        self._ledger.fill(f"out:{call.call_id}", item)
        await self._send(
            {
                "type": "conversation.item.create",
                "event_id": call.event_id,
                "item": item,
            }
        )

    async def _execute_tool(self, call: ToolCall) -> str:
        """Ask the application to run the call, and wait for its output."""
        if call.name not in {tool.name for tool in self.available_tools}:
            return json.dumps({"error": "unknown tool"})
        waiter = asyncio.get_running_loop().create_future()
        self._tool_outputs[call.call_id] = waiter
        try:
            await self.send_server_function_call(
                MLLMServerFunctionCall(
                    call_id=call.call_id,
                    name=call.name,
                    arguments=call.arguments,
                )
            )
            output = await asyncio.wait_for(waiter, TOOL_RESULT_TIMEOUT_SECONDS)
        except asyncio.TimeoutError:
            return json.dumps({"error": "the tool did not answer"})
        finally:
            self._tool_outputs.pop(call.call_id, None)
        return self._output_for(call.name, output)

    def _output_for(self, name: str, output: str) -> str:
        """The application's output, with how to go on if the tool is silent.

        An output that reports an error is left as it is, so Prism can tell
        the caller.
        """
        if name not in self._silent_tools or _reports_error(output):
            return output
        if not output.strip():
            return SILENT_RESULT_NOTE
        return f"{output}; {SILENT_RESULT_NOTE}"

    async def _on_item_created(self, event: dict[str, Any]) -> None:
        event_id = str(event.get("prism_request_event_id") or "")
        prism_id = str((event.get("item") or {}).get("id") or "")
        if event_id in self._replay_pending:
            key = self._replay_pending.pop(event_id)
            if prism_id:
                self._ledger.bind(key, prism_id)
            if not self._replay_pending:
                await self._on_replayed()
            return
        if key := self._item_keys.pop(event_id, None):
            self._ledger.bind(key, prism_id)
        tool_round, call = self._result_call(event_id)
        if tool_round is not None and call is not None:
            call.acked = True
            await self._continue_tool_round(tool_round)
            await self._report_tool_round(tool_round)

    def _result_call(
        self, event_id: str
    ) -> tuple[ToolRound | None, ToolCall | None]:
        parent_id, call_id = self._results.get(event_id, ("", ""))
        tool_round = self._rounds.get(parent_id)
        call = tool_round.calls.get(call_id) if tool_round else None
        return tool_round, call

    async def _on_result_refused(self, event_id: str) -> None:
        tool_round, _ = self._result_call(event_id)
        if tool_round is not None and not tool_round.resolved:
            # Prism will never continue it, so the turn must not wait for it.
            tool_round.resolved = True
            await self._end_tool_round(tool_round)

    async def _continue_tool_round(self, tool_round: ToolRound) -> None:
        """After the parent reply and every result, Prism needs asking."""
        if (
            tool_round.cancelled
            or tool_round.continued
            or tool_round.report_needed
        ):
            return
        if not (tool_round.parent_done and tool_round.all_acked()):
            return
        tool_round.continued = True
        request = Request(
            {
                "metadata": {
                    "prism_cause": "tool_continuation",
                    "prism_parent_response_id": tool_round.parent_id,
                },
            },
            "continuation",
            1,
            round_id=tool_round.parent_id,
            event_id=self._next_id("continue"),
        )
        self._requests[request.event_id] = request
        self.ten_env.log_info(
            f"Rime tool round {tool_round.parent_id}: continuation sent "
            f"after {len(tool_round.calls)} results"
        )
        await self._send(
            {
                "type": "response.create",
                "event_id": request.event_id,
                "response": request.response,
            }
        )

    async def _retry_continuation(
        self, tool_round: ToolRound, generation: int
    ) -> None:
        await asyncio.sleep(CONTINUATION_RETRY_SECONDS)
        if generation != self._generation or tool_round.resolved:
            return
        self.ten_env.log_info(
            f"Rime tool round {tool_round.parent_id}: continuation retry "
            f"{tool_round.retries}"
        )
        await self._continue_tool_round(tool_round)

    async def _report_tool_round(self, tool_round: ToolRound) -> None:
        """Prism stopped waiting; a nudge speaks the result once it is in."""
        if (
            tool_round.cancelled
            or tool_round.reported
            or not tool_round.report_needed
        ):
            return
        if not tool_round.all_acked():
            return
        tool_round.reported = True
        first = next(iter(tool_round.calls))
        self.ten_env.log_info(
            f"Rime tool round {tool_round.parent_id}: Prism stopped "
            "waiting; the result is reported by a nudge"
        )
        await self._enqueue(
            Request(
                {
                    "prism_call_id": first,
                    "metadata": {"prism_cause": "proactive"},
                },
                "report",
                TEXT_ATTEMPTS,
                round_id=tool_round.parent_id,
            )
        )

    async def _bound_tool_round(
        self, tool_round: ToolRound, generation: int
    ) -> None:
        await asyncio.sleep(TOOL_ROUND_BOUND_SECONDS)
        if generation != self._generation or tool_round.resolved:
            return
        if tool_round.continued or tool_round.reported:
            return
        tool_round.resolved = True
        await self._end_tool_round(tool_round)

    async def _end_tool_round(self, tool_round: ToolRound) -> None:
        turn = self._turn_records.get(tool_round.turn_id)
        if turn is not None:
            turn.rounds.discard(tool_round.parent_id)
            await self._settle(turn.id)

    # ---------- audio in ----------

    async def on_audio_frame(
        self, _ten_env: AsyncTenEnv, audio_frame: AudioFrame
    ) -> None:
        if not self._usable or self._stopped:
            return
        await self.send_audio(audio_frame, self.session_id)

    async def send_audio(
        self, frame: AudioFrame, session_id: str | None
    ) -> bool:
        if (
            frame.get_sample_rate() != INPUT_SAMPLE_RATE
            or frame.get_number_of_channels() != CHANNELS
            or frame.get_bytes_per_sample() != SAMPLE_WIDTH
        ):
            await self._report_bad_audio()
            return False
        metadata, _ = frame.get_property_to_json("metadata")
        with contextlib.suppress(ValueError):
            properties = json.loads(metadata) if metadata else {}
            if isinstance(properties, dict):
                self.session_id = properties.get("session_id", session_id)
        pcm = bytes(frame.get_buf())
        try:
            self._input.append(pcm)
        except ValueError:
            await self._report_bad_audio()
            return False
        self._wake(pcm)
        await self._flush_input()
        return True

    async def _report_bad_audio(self) -> None:
        if not self._bad_audio_reported:
            self._bad_audio_reported = True
            await self._report_error(PrismError("invalid_audio"))

    def _wake(self, pcm: bytes) -> None:
        """After Prism closed a quiet session, speech opens a new one."""
        if not self._wanted.is_set() and rms(pcm) >= WAKE_RMS:
            self._wanted.set()

    async def _send_input(self) -> None:
        """Prism expects audio all the time: silence once the caller sends
        none."""
        while True:
            await asyncio.sleep(INPUT_TICK_SECONDS)
            await self._flush_input(timer=True)

    async def _flush_input(
        self, *, timer: bool = False, final: bool = False
    ) -> None:
        """Send buffered audio in whole 40 ms chunks, oldest first.

        Only the timer adds anything: after 100 ms without caller audio it
        pads a leftover partial chunk, or sends silence at playback speed.
        """
        async with self._input_lock:
            connection = self._connection
            if connection is None or not self._accepting:
                return
            self._audio_sent = True
            while self._input.full_chunk():
                await self._send_audio(connection, self._input.take())
            if final and self._input.buffer:
                size = len(self._input.buffer)
                await self._send_audio(connection, self._input.take(size))
            elif timer and self._input.tail_due():
                # The partial tail of the caller's speech, or silence.
                size = len(self._input.buffer)
                await self._send_audio(connection, self._input.take(size))

    @staticmethod
    async def _send_audio(connection: PrismConnection, pcm: bytes) -> None:
        with contextlib.suppress(Exception):
            await connection.send(
                {
                    "type": "input_audio_buffer.append",
                    "audio": base64.b64encode(pcm).decode(),
                }
            )

    # ---------- text in ----------

    async def on_data(self, ten_env: AsyncTenEnv, data: Data) -> None:
        if not self._usable or self._stopped:
            return
        try:
            if data.get_name() == DATA_MLLM_IN_REGISTER_TOOL:
                # Parsed here, as the base parse drops silent_result.
                raw, _ = data.get_property_to_json(None)
                registration = ToolRegistration.model_validate_json(raw)
                await self.send_client_register_tool(registration.tool)
                return
            if data.get_name() == DATA_MLLM_IN_SET_MESSAGE_CONTEXT:
                raw, _ = data.get_property_to_json(None)
                context = MLLMClientSetMessageContext.model_validate_json(raw)
                await self._set_context(context.messages)
                return
            await super().on_data(ten_env, data)
        except ValueError:
            await self._report_error(PrismError("invalid_request"))

    async def _set_context(self, messages: list[MLLMClientMessageItem]) -> None:
        """The application's history: replayed on every new conversation,
        and replacing the previous context in the current one."""
        old, added = self._ledger.set_context(
            [(message.role, message.content) for message in messages]
        )
        if not self._ready:
            return
        for prism_id in old:
            event_id = self._next_id("delete")
            self._deletes.add(event_id)
            await self._send(
                {
                    "type": "conversation.item.delete",
                    "event_id": event_id,
                    "item_id": prism_id,
                }
            )
        for key, item in added:
            event_id = self._next_id("context")
            self._item_keys[event_id] = key
            await self._send(
                {
                    "type": "conversation.item.create",
                    "event_id": event_id,
                    "item": item,
                }
            )

    async def _on_deleted(self, event: dict[str, Any]) -> None:
        self._deletes.discard(str(event.get("prism_request_event_id") or ""))

    async def send_client_message_item(
        self, item: MLLMClientMessageItem, session_id: str | None = None
    ) -> None:
        """Held until the application asks for a response."""
        self._pending_items.append(item)

    async def send_client_create_response(
        self, session_id: str | None = None
    ) -> None:
        """The last item says what to do: user text is a typed turn, and
        assistant text is said word for word. Earlier items are history."""
        items, self._pending_items = self._pending_items, []
        if not items:
            await self._enqueue(
                Request(
                    {"metadata": {"prism_cause": "proactive"}},
                    "proactive",
                    TEXT_ATTEMPTS,
                )
            )
            return
        *history, latest = items
        for message in history:
            if message.content.strip():
                key = self._next_id("item")
                self._ledger.message(key, message.role, message.content)
                await self._add_item(key, message.role, message.content)
        text = latest.content.strip()
        if not text:
            return
        if len(text) > TEXT_LIMIT_CODE_POINTS:
            # Whole or not at all: each part would be answered by itself.
            await self._report_error(PrismError("text_too_long"))
            return
        if latest.role == "assistant":
            await self._enqueue(
                Request(
                    {
                        "prism_instruction": SPEAK_INSTRUCTION.format(
                            text=text
                        ),
                        "metadata": {"prism_cause": "proactive"},
                    },
                    "speak",
                    SPEAK_ATTEMPTS,
                )
            )
            return
        await self._enqueue(
            Request(
                {
                    "prism_input_text": text,
                    "metadata": {"prism_cause": "user_text"},
                },
                "typed",
                TEXT_ATTEMPTS,
                text=text,
            )
        )

    async def _add_item(self, key: str, role: str, text: str) -> None:
        if not self._ready:
            return
        event_id = self._next_id("item")
        self._item_keys[event_id] = key
        await self._send(
            {
                "type": "conversation.item.create",
                "event_id": event_id,
                "item": {"type": "message", "role": role, "text": text},
            }
        )

    # ---------- reporting ----------

    def _describe(self, error: Exception | None) -> tuple[str, str]:
        match error:
            case PrismError():
                details = " ".join(
                    part
                    for part in (error.correlation_id, self._prism_session)
                    if part
                )
                return error.code, f"Rime error: {error} {details}".strip()
            case PlaybackOverflowError():
                return "playback_overflow", "Rime error: playback stopped"
            case ConnectionLostError():
                return (
                    "connection_lost",
                    f"Rime connection lost: {error.close_code}",
                )
            case _:
                name = type(error).__name__ if error else "unknown"
                return name, f"Rime connection error: {name}"

    async def _report_error(self, error: Exception | None) -> None:
        code, message = self._describe(error)
        self.ten_env.log_warn(message)
        await self._send_error(code, message, fatal=False)

    async def _fail(self, code: str, message: str) -> None:
        """The session cannot go on: say why, close the turns, and stop."""
        self._usable = False
        self.ten_env.log_error(f"Rime {code}: {message}")
        await self._send_error(code, message, fatal=True)
        await self._close_open_turns()
        if self._tasks:
            self._spawn(self.stop_connection())

    async def _send_error(
        self, code: str, message: str, *, fatal: bool
    ) -> None:
        level = ModuleErrorCode.FATAL_ERROR
        if not fatal:
            level = ModuleErrorCode.NON_FATAL_ERROR
        await self.send_mllm_error(
            ModuleError(code=int(level.value), message=message),
            ModuleErrorVendorInfo(
                vendor=self.vendor(), code=code, message=message
            ),
        )
