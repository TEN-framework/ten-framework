#
# This file is part of TEN Framework, an open source project.
# Licensed under the Apache License, Version 2.0.
# See the LICENSE file for more information.
#
"""Turns streamed text into pieces that Aniwaffle can speak on their own.

See https://aniwaffle.com/docs/emotion-tags for the tags. Each piece is
synthesized separately, so tags that span pieces are closed and reopened.
"""

import re
from collections.abc import Iterator

# Paired tags by layer. An outer tag must belong to an earlier layer.
_LAYERS = (
    "center left:near left:far right:near right:far",
    "happy sad angry afraid disgusted surprised embarrassed aroused",
    "whispering shouting",
)
_LAYER = {tag: i for i, tags in enumerate(_LAYERS) for tag in tags.split()}
_SOUNDS = (
    "sighing|gasping|panting|sniffing|laughing|groaning|crying|coughing|licking"
)

_TAG = rf"<(?P<end>/?)(?P<tag>{'|'.join(_LAYER)})>"
_SOUND = rf"\[(?:{_SOUNDS})\]"
_MARKUP = re.compile(
    # A Markdown link keeps its words. The limits bound what is held back.
    r"\[(?P<words>[^\[\]<\r\n]{0,200})\]\([^()\s]{0,1000}\)"
    rf"|(?P<keep>\\[\\\[<]|{_SOUND})|{_TAG}"
    # The end of the text so far may be the first half of any of these.
    r"|(?P<partial>(?:\\|</?[a-z:]{0,11}"
    r"|\[[^\[\]<\r\n]{0,200}(?:\](?:\([^()\s]{0,1000})?)?)\Z)"
    r"|(?P<literal>[\\\[<])"
)
_UNIT = re.compile(rf"{_TAG}|{_SOUND}|\\.|.", re.DOTALL)
# An escaped tag is text, also in front of an end tag.
_EMPTY_SPAN = re.compile(r"(\\.)|<([a-z:]+)></\2>")
_SENTENCE_END = re.compile(r"[.!?…]+[\"'”’)\]]*(?=\s)|[。！？]+[」』”’）]*|\n")
_SPACE = re.compile(r"\s+")


def text_length(text: str) -> int:
    """Length in UTF-16 code units, which is how Aniwaffle counts text."""
    return len(text.encode("utf-16-le", "surrogatepass")) // 2


def is_speakable(text: str) -> bool:
    """Punctuation or an emoji alone would be spoken as noise."""
    return any(
        unit["tag"] is None and any(char.isalnum() for char in unit[0])
        for unit in _UNIT.finditer(text)
    )


class SpeechText:
    """The text of one TEN request."""

    def __init__(self, limit: int) -> None:
        self._limit = limit
        self._raw = ""  # not read yet, may end inside a tag
        self._ready = ""  # valid text that is not returned yet
        self._open: list[str] = []  # tags that are open before `_ready`
        self._last_open: list[str] = []  # and after it
        self._at_start = True

    def feed(self, text: str, end: bool) -> Iterator[str]:
        """Add text and yield what can be spoken now."""
        self._raw += text
        if self._at_start and not self._skip_thinking(end):
            return
        self._read(end)
        # Text without words waits for the words after it, up to the limit.
        while (
            is_speakable(self._ready) or text_length(self._ready) > self._limit
        ):
            piece = self._take()
            if is_speakable(piece):
                yield piece

    def _skip_thinking(self, end: bool) -> bool:
        """Drop a <think> block at the start; some TEN LLMs forward it."""
        text = self._raw.lstrip()
        if text.startswith("<think>"):
            _, closed, self._raw = text.partition("</think>")
            if not closed:
                # Keep only what may be the first half of the closing tag.
                self._raw = "<think>" + text[7:][-7:]
                return False
        elif not end and "<think>".startswith(text):
            return False
        self._at_start = False
        return True

    def _read(self, end: bool) -> None:
        raw, self._raw = self._raw, ""

        def replace(match: re.Match[str]) -> str:
            if match["partial"] is not None and not end:
                self._raw = match[0]
                return ""
            if match["tag"] is not None:
                return self._nest(match["tag"], bool(match["end"]))
            if match["keep"] is not None:
                return match[0]
            text = match[0] if match["words"] is None else match["words"]
            return re.sub(r"([\\\[<])", r"\\\1", text)

        self._ready += _MARKUP.sub(replace, raw)

    def _nest(self, tag: str, closing: bool) -> str:
        """Apply a tag, closing the tags it cannot be inside of."""
        stack = self._last_open
        if closing and tag not in stack:
            return ""
        closed = ""
        while stack and _LAYER[stack[-1]] >= _LAYER[tag]:
            closed += f"</{stack.pop()}>"
        if closing:
            return closed
        stack.append(tag)
        return f"{closed}<{tag}>"

    def _take(self) -> str:
        """Cut off the next piece: all text, or whole sentences, or words."""
        opening = "".join(f"<{tag}>" for tag in self._open)
        length = len(opening)
        stack = self._open
        cuts = {}  # position: the tags that are open there
        for unit in _UNIT.finditer(self._ready):
            if unit["tag"] is not None:
                stack = stack[:-1] if unit["end"] else [*stack, unit["tag"]]
            length += text_length(unit[0])
            if length + len(_closing(stack)) > self._limit:
                break
            cuts[unit.end()] = stack
        end = max(cuts)
        if end < len(self._ready):
            for pattern in (_SENTENCE_END, _SPACE):
                ends = [m.end() for m in pattern.finditer(self._ready[:end])]
                if ends and is_speakable(self._ready[: ends[-1]]):
                    end = ends[-1]
                    break
        self._open = cuts[end]
        piece = opening + self._ready[:end] + _closing(self._open)
        self._ready = self._ready[end:]
        while (shorter := _EMPTY_SPAN.sub(r"\1", piece)) != piece:
            piece = shorter
        return piece


def _closing(stack: list[str]) -> str:
    return "".join(f"</{tag}>" for tag in reversed(stack))
