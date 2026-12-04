"""What this extension keeps about one call: turns, replies, tools, history."""

import asyncio
import copy
from dataclasses import dataclass, field
from typing import Any

UNKNOWN_OUTCOME = '{"error": "outcome unknown, connection lost"}'


@dataclass
class Reply:
    """One Prism reply, from response.created to its last sample played."""

    id: str
    turn_id: int
    item_id: str = ""
    text: str = ""
    final_text: str | None = None
    done: bool = False
    drain_token: str = ""
    tool_calls: bool = False
    # Stopped before it all played: by the caller or by a flush.
    cut: bool = False
    heard_ms: int = 0
    received_ms: int = 0
    # Stopped by a flush, so Prism has to be told playback ended.
    flushed: bool = False
    kept_text: str | None = None
    truncate_acked: bool = False
    restored: bool = False
    drained_sent: bool = False
    # Prism keeps the settings a reply started with, interruption included.
    interruptible: bool = True

    def spoken_text(self) -> str:
        return self.final_text if self.final_text is not None else self.text


@dataclass
class Turn:
    """One conversational turn, which can span several replies and a tool
    round. Its replies share one assistant caption, which ends once."""

    id: int
    caller: bool
    replies: list[str] = field(default_factory=list)
    rounds: set[str] = field(default_factory=set)
    final: bool = False
    caption: str = ""
    caption_closed: bool = False


class TurnIds:
    """Numbers turns and finds the turn of a Prism item or reply."""

    def __init__(self) -> None:
        self._last = 0
        self._by_key: dict[str, int] = {}

    def alloc(self) -> int:
        self._last += 1
        return self._last

    def bind(self, key: str, turn_id: int) -> None:
        if key:
            self._by_key[key] = turn_id

    def find(self, key: str) -> int | None:
        return self._by_key.get(key) if key else None


@dataclass
class ToolCall:
    call_id: str
    name: str
    arguments: str
    acked: bool = False
    event_id: str = ""
    task: asyncio.Task[Any] | None = None


@dataclass
class ToolRound:
    """The tool calls of one reply, until Prism continues or reports them."""

    parent_id: str
    turn_id: int
    calls: dict[str, ToolCall] = field(default_factory=dict)
    parent_done: bool = False
    cancelled: bool = False
    continued: bool = False
    report_needed: bool = False
    reported: bool = False
    resolved: bool = False
    retries: int = 0

    def all_acked(self) -> bool:
        return bool(self.calls) and all(
            call.acked for call in self.calls.values()
        )


@dataclass
class Request:
    """A response.create this extension sends: a typed turn or a nudge."""

    response: dict[str, Any]
    purpose: str
    attempts: int
    round_id: str = ""
    text: str = ""
    event_id: str = ""
    # Overtaken by a flush or by caller speech: its reply, when it starts,
    # is cancelled.
    stale: bool = False

    @property
    def cause(self) -> str:
        metadata = self.response.get("metadata") or {}
        return str(metadata.get("prism_cause") or "")


def heard_prefix(text: str, heard_ms: int, received_ms: int) -> str:
    """The share of a reply's words that played, rounded down to a word."""
    if heard_ms <= 0 or not text:
        return ""
    if received_ms <= 0 or heard_ms >= received_ms:
        return text
    cut = int(len(text) * heard_ms / received_ms)
    if cut < len(text) and not text[cut].isspace():
        cut = text.rfind(" ", 0, cut + 1)
    return text[: max(cut, 0)].rstrip()


@dataclass
class LedgerEntry:
    item: dict[str, Any] | None = None
    prism_id: str = ""


class Ledger:
    """The conversation as the caller heard it, to give a new connection.

    A new Prism connection is a new conversation with no memory, so this is
    the source of truth for what to replay: the context the application set,
    then the call itself. Entries keep their place from the moment they are
    known to exist and are filled in when their text is final.
    """

    def __init__(self) -> None:
        self._context: dict[str, LedgerEntry] = {}
        self._entries: dict[str, LedgerEntry] = {}
        self._context_sets = 0

    def _entry(self, key: str) -> LedgerEntry:
        entry = self._context.get(key) or self._entries.get(key)
        if entry is None:
            entry = self._entries[key] = LedgerEntry()
        return entry

    def set_context(
        self, messages: list[tuple[str, str]]
    ) -> tuple[list[str], list[tuple[str, dict[str, Any]]]]:
        """Replace the context; return the old one's Prism ids, and the new
        one's keys and items."""
        old = [entry.prism_id for entry in self._context.values()]
        self._context_sets += 1
        self._context = {}
        added = []
        for index, (role, text) in enumerate(messages):
            if not text:
                continue
            key = f"context:{self._context_sets}:{index}"
            item = {"type": "message", "role": role, "text": text}
            self._context[key] = LedgerEntry(item)
            added.append((key, copy.deepcopy(item)))
        return [prism_id for prism_id in old if prism_id], added

    def reserve(self, key: str) -> None:
        self._entry(key)

    def fill(self, key: str, item: dict[str, Any]) -> None:
        self._entry(key).item = item

    def has(self, key: str) -> bool:
        entry = self._context.get(key) or self._entries.get(key)
        return entry is not None and entry.item is not None

    def message(self, key: str, role: str, text: str) -> None:
        self.fill(key, {"type": "message", "role": role, "text": text})

    def bind(self, key: str, prism_id: str) -> None:
        """The id Prism gave the entry in the current conversation."""
        self._entry(key).prism_id = prism_id

    def forget_ids(self) -> None:
        """A new conversation: Prism's ids from the old one mean nothing."""
        for entry in (*self._context.values(), *self._entries.values()):
            entry.prism_id = ""

    def drop(self, key: str) -> None:
        """Prism refused this item: never replay it, or the rest of its tool
        call, which would refer to it."""
        keys = [key]
        for prefix in ("call:", "out:"):
            if key.startswith(prefix):
                call_id = key.removeprefix(prefix)
                keys = [f"call:{call_id}", f"out:{call_id}"]
        for each in keys:
            self._entry(each).item = None

    def close_calls(self) -> None:
        """A call with no result is replayed as unknown and never run again."""
        for key in list(self._entries):
            if not key.startswith("call:"):
                continue
            call_id = key.removeprefix("call:")
            if self.has(key) and not self.has(f"out:{call_id}"):
                self.fill(
                    f"out:{call_id}",
                    {
                        "type": "function_call_output",
                        "call_id": call_id,
                        "output": UNKNOWN_OUTCOME,
                    },
                )

    def items(self) -> list[tuple[str, dict[str, Any]]]:
        entries = (*self._context.items(), *self._entries.items())
        return [
            (key, copy.deepcopy(entry.item))
            for key, entry in entries
            if entry.item is not None
            and (
                entry.item.get("type") != "message"
                or str(entry.item.get("text") or "")
            )
        ]
