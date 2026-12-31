import random
import re

import pytest

from aniwaffle_tts_python import text as text_module
from aniwaffle_tts_python.text import SpeechText, is_speakable, text_length

LAYERS = [set(tags.split()) for tags in text_module._LAYERS]
CONTROLS = re.compile(
    r"\\[\\\[<]|</?[A-Za-z][A-Za-z0-9_:-]*>|\[[^\[\]\r\n]*\]|[<\[]/?[A-Za-z]"
)


def assert_valid(piece, limit):
    """The rules by which Aniwaffle accepts or refuses a text."""
    assert text_length(piece) <= limit
    assert is_speakable(piece)
    stack = []
    for match in CONTROLS.finditer(piece):
        token = match[0]
        if token[0] == "\\":
            continue
        if token[0] == "[":
            assert re.fullmatch(text_module._SOUND, token), token
            continue
        tag = token.strip("</>")
        layer = next(i for i, tags in enumerate(LAYERS) if tag in tags)
        if token[1] == "/":
            assert stack.pop() == (layer, tag)
        else:
            assert not stack or stack[-1][0] < layer
            stack.append((layer, tag))
    assert not stack


def pieces(*chunks, limit=500):
    text = SpeechText(limit)
    result = []
    for index, chunk in enumerate(chunks):
        result += text.feed(chunk, index == len(chunks) - 1)
    for piece in result:
        assert_valid(piece, limit)
    return result


def words(parts):
    text = re.sub(r"\\[\\\[<]", " ", "".join(parts))
    text = re.sub(text_module._TAG, "", text)
    return "".join(char for char in text if char.isalnum())


@pytest.mark.parametrize(
    "chunks,expected",
    [
        # Our tags and escapes pass, other markup is spoken.
        (["<happy>Hi</happy> [laughing]"], ["<happy>Hi</happy> [laughing]"]),
        (["Press [Enter] now"], [r"Press \[Enter] now"]),
        (["a < b, C:\\d <b>x</b>"], [r"a \< b, C:\\d \<b>x\</b>"]),
        ([r"\[laughing] \<happy> \\"], [r"\[laughing] \<happy> \\"]),
        (["See [the docs](https://a.test/b)."], ["See the docs."]),
        (["[laughing]"], ["[laughing]"]),
        # Tags may arrive in parts.
        (["<hap", "py>Hi</hap", "py> you"], ["<happy>Hi</happy>", " you"]),
        (["Ha [laug", "hing] ha"], ["Ha ", "[laughing] ha"]),
        (["A [doc](https:", "//a.", "test) b"], ["A ", "doc b"]),
        (["a\\", "[b"], ["a", r"\[b"]),
        (["a [b", "] c"], ["a ", r"\[b] c"]),
        (["a <", ""], ["a "]),
        # Each piece is spoken on its own, so spans are closed and reopened.
        (
            ["<happy>One. ", "Two.</happy> Three."],
            ["<happy>One. </happy>", "<happy>Two.</happy> Three."],
        ),
        (["Hi <happy>", "you"], ["Hi ", "<happy>you</happy>"]),
        # One tag per layer; a tag without its partner is not an error.
        (["<sad>A <happy>b"], ["<sad>A </sad><happy>b</happy>"]),
        (["<shouting>A <sad>b"], ["<shouting>A </shouting><sad>b</sad>"]),
        (["A</happy> b"], ["A b"]),
        (
            ["<sad><whispering>A</sad> b"],
            ["<sad><whispering>A</whispering></sad> b"],
        ),
        (["<sad>A \\<sad></sad>"], ["<sad>A \\<sad></sad>"]),
        # Text without words waits for words, or is dropped.
        (["😊", " Hi.", "。"], ["😊 Hi."]),
        (["<happy>...</happy>", "\n"], []),
        ([":-)", ""], []),
        # Some LLM extensions forward the thinking of the model.
        (["<think>a [b] <c>\n</think>\n\nHi"], ["\n\nHi"]),
        ([" <th", "ink>a</th", "ink", ">Hi"], ["Hi"]),
        (["<think>never ", "closed"], []),
        (["Hi <think>"], [r"Hi \<think>"]),
        (["<thin", " ice>"], [r"\<thin ice>"]),
    ],
)
def test_text_rules(chunks, expected):
    assert pieces(*chunks) == expected


def test_held_back_markup_is_bounded():
    text = SpeechText(500)
    for chunk in ("Go <think>", "<think>" + "x" * 5000, "[" + "y" * 5000):
        list(text.feed(chunk, False))
        assert len(text._raw) + len(text._ready) < 1500
    text = SpeechText(500)
    for chunk in ["<think>"] + ["x" * 100] * 100 + [" "] * 100:
        assert not list(text.feed(chunk, False))
        assert len(text._raw) < 20
    text = SpeechText(500)
    for _ in range(100):
        assert not list(text.feed("." * 100, False))
        assert len(text._ready) <= 500


def test_a_span_over_the_limit_is_closed_and_reopened_inside_it():
    first, second = pieces(f"<happy>{'a' * 495}</happy>")
    assert first == f"<happy>{'a' * 485}</happy>"
    assert second == f"<happy>{'a' * 10}</happy>"
    # The smallest allowed limit, with every layer open.
    tags = "<right:near><embarrassed><whispering>"
    parts = pieces(f"{tags}{'😊a' * 200}[laughing]", limit=100)
    assert "".join(re.sub("<[^>]*>", "", p) for p in parts) == (
        "😊a" * 200 + "[laughing]"
    )


def test_long_text_is_split_after_sentences_then_words():
    sentence = "This one is about sixty characters long, as you can count. "
    assert pieces(sentence * 3, limit=130) == [
        (sentence * 2)[:-1],
        " " + sentence,
    ]
    japanese = "これは長い文です。"
    assert pieces(japanese * 20, limit=100) == [japanese * 11, japanese * 9]
    words = "word " * 50
    assert pieces(words, limit=102) == [
        "word " * 20,
        "word " * 20,
        "word " * 10,
    ]
    # No piece holds only the space between the parts; pieces() checks it.
    assert pieces(f"Hi. <happy>{'b' * 60}.</happy>{' ' * 300}c", limit=100)


def test_any_split_of_any_text_gives_valid_pieces():
    rng = random.Random(1)
    parts = "<happy> </happy> <sad> </sad> <whispering> </whispering> <center>"
    parts = parts.split() + ["[laughing]", "[x]", "\\", "<", "[", "](u)", "。"]
    parts += ["word", " ", ". ", "長い", "😊", "a" * 60]
    for _ in range(300):
        text = "".join(rng.choices(parts, k=40))
        cuts = sorted(rng.choices(range(len(text)), k=5))
        chunks = [text[a:b] for a, b in zip([0, *cuts], [*cuts, len(text)])]
        limit = rng.choice([100, 120, 500])
        assert words(pieces(*chunks, limit=limit)) == words(
            pieces(text, limit=20000)
        )
