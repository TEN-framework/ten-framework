#
# This file is part of TEN Framework.
# Licensed under the Apache License, Version 2.0.
# See the LICENSE file in the root directory of this source tree.
#
"""Deterministic checks for the vendor timing hooks.

The hooks build the reference that the live subtitle case compares against
TEN output, so their spacing rules and request bookkeeping are checked here
without a provider connection.
"""

import json
from fractions import Fraction
from types import SimpleNamespace

import pytest

from .timing_hooks.base import ReferenceWord
from .timing_hooks.bytedance import ByteDanceTimingHook
from .timing_hooks.bytedance_duplex import ByteDanceDuplexTimingHook
from .timing_hooks.cartesia import _add_spacing_groups
from .timing_hooks.cosy import CosyTimingHook
from .timing_hooks.elevenlabs import ElevenLabsTimingHook
from .timing_hooks.minimax import MiniMaxTimingHook
from .timing_hooks.typecast import (
    TypecastTimingHook,
    resampled_samples,
    timestamps_url,
)

# The cartesia client's own spacing fixtures (cartesia_tts/tests/test_basic.py)
# plus two-group cases, with the tokens the client emits for the same input.
CARTESIA_SPACING_FIXTURES = [
    ([["is", "your"]], [["is", " ", "your"]]),
    ([[".", "If"]], [[".", " ", "If"]]),
    ([["(", "hello"]], [["(", "hello"]]),
    ([["hello", ","]], [["hello", ","]]),
    ([["你", "好"]], [["你", "好"]]),
    ([["中", "English"]], [["中", "English"]]),
    ([["Hello", "world", "!"]], [["Hello", " ", "world", "!"]]),
    ([["hello"], ["world"]], [["hello"], [" ", "world"]]),
    ([["hello"], [".", "world"]], [["hello"], [" ", ".", " ", "world"]]),
    ([["hello"], [",", "world"]], [["hello"], [" ", ",", " ", "world"]]),
    ([["你"], ["好"]], [["你"], [" ", "好"]]),
]


def _word(text, start_ms=0, end_ms=0):
    return ReferenceWord(text, Fraction(start_ms), Fraction(end_ms))


def _reference_tokens(groups):
    return [
        [word.word for word in group]
        for group in _add_spacing_groups(
            [[_word(text) for text in group] for group in groups]
        )
    ]


@pytest.mark.parametrize(("groups", "expected"), CARTESIA_SPACING_FIXTURES)
def test_cartesia_hook_matches_client_spacing(groups, expected):
    assert _reference_tokens(groups) == expected


def _alignment_payload(request_id, chars, starts, durations):
    return json.dumps(
        {
            "contextId": request_id,
            "alignment": {
                "chars": chars,
                "charStartTimesMs": starts,
                "charDurationsMs": durations,
            },
        }
    )


def test_elevenlabs_reference_preserves_first_word_offsets_per_request():
    hook = ElevenLabsTimingHook()

    for request_id, first_start in (
        ("first", 40),
        ("second", 5),
    ):
        hook.begin_request(request_id)
        hook.observe_receive(
            _alignment_payload(
                request_id,
                ["h", "i"],
                [first_start, first_start + 20],
                [20, 20],
            )
        )
        words = hook.reference(request_id).captions[0]
        assert [word.word for word in words] == ["hi"]
        # Each request keeps its own provider offset; no capture state leaks
        # from the previous request.
        assert words[0].start_ms == first_start
        assert words[0].end_ms == first_start + 40


def test_minimax_reference_keeps_request_relative_word_times():
    hook = MiniMaxTimingHook()
    hook.begin_request("req-minimax")
    hook.observe_send(
        json.dumps(
            {
                "event": "task_start",
                "audio_setting": {
                    "format": "pcm",
                    "sample_rate": 16000,
                    "channels": 1,
                },
            }
        )
    )

    for subtitle in (
        {
            "text": "First ",
            "time_begin": 85,
            "time_end": 320,
            "timestamped_words": [
                {
                    "word": "First",
                    "word_begin": 0,
                    "word_end": 5,
                    "time_begin": 85,
                    "time_end": 200,
                },
                {
                    "word": "First",
                    "word_begin": 0,
                    "word_end": 5,
                    "time_begin": 85,
                    "time_end": 300,
                },
                {
                    "word": "[SPACE]",
                    "word_begin": 5,
                    "word_end": 12,
                    "time_begin": 300,
                    "time_end": 320,
                },
            ],
        },
        {
            "text": "Second",
            "time_begin": 1300,
            "time_end": 1600,
            "timestamped_words": [
                {
                    "word": "Second",
                    "word_begin": 0,
                    "word_end": 6,
                    "time_begin": 1300,
                    "time_end": 1600,
                },
            ],
        },
    ):
        hook.observe_receive(
            json.dumps(
                {
                    "data": {
                        "audio": "00" * 1600,
                        "subtitle": subtitle,
                    },
                }
            )
        )

    reference = hook.reference("req-minimax")
    assert reference.error is None
    assert reference.pcm_bytes == 3200
    first, second = reference.captions
    assert [(word.word, word.start_ms, word.end_ms) for word in first] == [
        ("First", 85, 300),
        (" ", 300, 320),
    ]
    # Word times are request-relative; the segment's time_begin is not added
    # a second time.
    assert [(word.word, word.start_ms, word.end_ms) for word in second] == [
        ("Second", 1300, 1600),
    ]


def _duplex_message(event, payload=None, payload_json=None):
    return SimpleNamespace(
        event=event, payload=payload, payload_json=payload_json
    )


def _duplex_hook():
    hook = ByteDanceDuplexTimingHook()
    hook.sample_rate = 16000
    hook.events = {
        "chunk": 352,
        "sentence_start": 350,
        "sentence_end": 351,
    }
    return hook


def test_duplex_reference_follows_sentence_audio_positions():
    hook = _duplex_hook()
    hook.begin_request("req-1")

    hook._capture(_duplex_message(350))
    hook._capture(_duplex_message(352, payload=b"\x00" * 3200))
    hook._capture(
        _duplex_message(
            351,
            payload_json=json.dumps(
                {
                    "words": [
                        {
                            "word": "hi",
                            "startTime": 0.042667,
                            "endTime": 0.062667,
                        },
                        {"word": "there", "startTime": 0.07, "endTime": 0.09},
                    ]
                }
            ),
        )
    )
    hook._capture(_duplex_message(350))
    hook._capture(_duplex_message(352, payload=b"\x00" * 1600))
    hook._capture(
        _duplex_message(
            351,
            payload_json=json.dumps(
                {
                    "words": [
                        {"word": "again", "startTime": 0.11, "endTime": 0.13},
                    ],
                }
            ),
        )
    )

    reference = hook.reference("req-1")
    assert reference.error is None
    assert reference.pcm_bytes == 4800
    first, second = reference.captions
    # Provider times are cumulative for the request, so sentence boundaries do
    # not add another offset.
    assert [word.word for word in first] == ["hi", "there"]
    assert first[0].start_ms == 42
    assert first[1].start_ms == 70
    assert second[0].word == "again"
    assert second[0].start_ms == 110
    assert second[0].end_ms == 130


def test_bytedance_reference_keeps_leading_silence_offset():
    hook = ByteDanceTimingHook()
    hook.sample_rate = 16000
    hook.begin_request("req-1")
    session = SimpleNamespace(
        original_request_id="req-1", tts_input=SimpleNamespace()
    )

    hook._observe_frontend_msg(
        session,
        json.dumps(
            {
                "frontend": json.dumps(
                    {
                        "words": [
                            {
                                "word": "hello",
                                "start_time": 30,
                                "end_time": 130,
                            },
                            {
                                "word": "world",
                                "start_time": 140,
                                "end_time": 240,
                            },
                        ]
                    }
                )
            }
        ),
    )
    hook._observe_response(
        session,
        (
            SimpleNamespace(frame=b"\x00" * 3200, text_result=object()),
            None,
        ),
    )
    hook._observe_response(
        session, (SimpleNamespace(frame=b"", text_result=None), None)
    )

    reference = hook.reference("req-1")
    assert reference.error is None
    assert reference.pcm_bytes == 3200
    words = reference.captions[0]
    # Provider offsets are kept, and the session's own word space is mirrored.
    assert [word.word for word in words] == ["hello", " world"]
    assert words[0].start_ms == 30
    assert words[0].end_ms == 130
    assert words[1].start_ms == 140
    assert words[1].end_ms == 240


def test_cosy_reference_deduplicates_request_scoped_indexes_across_sentences():
    hook = CosyTimingHook()
    hook.sample_rate = 24000
    hook.begin_request("req-cosy")

    def message(index, event_type, words):
        return json.dumps(
            {
                "header": {"event": "result-generated"},
                "payload": {
                    "output": {
                        "type": event_type,
                        "sentence": {"index": index, "words": words},
                    }
                },
            }
        )

    words = [
        {
            "text": "今",
            "begin_time": 0,
            "end_time": 100,
            "begin_index": 98,
            "end_index": 99,
        },
        {
            "text": "道",
            "begin_time": 100,
            "end_time": 200,
            "begin_index": 99,
            "end_index": 100,
        },
    ]
    hook.observe_receive(message(5, "sentence-end", words))
    hook.observe_receive(message(6, "sentence-end", words))

    reference = hook.reference("req-cosy")
    assert [[word.word for word in group] for group in reference.captions] == [
        ["今", "道"]
    ]


def _typecast_wav(frames, rate=44100, width=2):
    import io
    import wave

    out = io.BytesIO()
    with wave.open(out, "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(width)
        wav.setframerate(rate)
        wav.writeframes(b"\x01" * width * frames)
    return out.getvalue()


def _typecast_payload(frames, words, rate=44100, audio_format="wav", width=2):
    import base64

    return {
        "audio": base64.b64encode(_typecast_wav(frames, rate, width)).decode(),
        "audio_format": audio_format,
        "audio_duration": frames / rate,
        "words": [
            {"text": text, "start": start, "end": end}
            for text, start, end in words
        ],
    }


def test_typecast_reference_offsets_segments_on_the_output_clock():
    hook = TypecastTimingHook()
    hook.begin_request("req-typecast")
    # 44101 frames at 44.1 kHz map to 32001 samples at 32 kHz.
    hook.observe_receive(
        _typecast_payload(44101, [("Hello", 0.042, 0.4), ("there.", 0.5, 0.9)]),
        "req-typecast",
    )
    hook.observe_receive(
        _typecast_payload(4410, [("Again.", 0.01, 0.09)]), "req-typecast"
    )

    reference = hook.reference("req-typecast")

    assert reference.error is None
    assert (reference.sample_rate, reference.channels) == (32000, 1)
    assert reference.pcm_bytes == 2 * (32001 + 3200)
    assert [[word.word for word in group] for group in reference.captions] == [
        ["Hello", " ", "there."],
        [" ", "Again."],
    ]
    first, _, second = reference.captions[0]
    # The nonzero first-word offset is kept exactly.
    assert first.start_ms == Fraction(42) and first.end_ms == 400
    assert second.start_ms == 500
    # The second segment starts after 32001 samples, 1000.03125 ms.
    again = reference.captions[1][1]
    assert again.start_ms == Fraction(32001 * 1000, 32000) + 10
    assert again.end_ms == Fraction(32001 * 1000, 32000) + 90


def test_typecast_reference_resets_per_request_and_rejects_other_requests():
    hook = TypecastTimingHook()
    hook.begin_request("first")
    hook.observe_receive(_typecast_payload(441, [("one", 0.2, 0.3)]), "first")
    hook.begin_request("second")
    # A late response captured for the first request is not the second's.
    hook.observe_receive(_typecast_payload(441, [("old", 0.0, 0.1)]), "first")
    hook.observe_receive(
        _typecast_payload(441, [("two", 0.005, 0.01)]), "second"
    )

    reference = hook.reference("second")
    assert reference.error is None
    assert [[word.word for word in group] for group in reference.captions] == [
        ["two"]
    ]
    assert reference.captions[0][0].start_ms == 5
    assert reference.pcm_bytes == 2 * 320
    assert "another request" in hook.reference("first").error


@pytest.mark.parametrize(
    ("payload", "reason"),
    [
        (
            _typecast_payload(441, [("a", 0, 0.01)], audio_format="mp3"),
            "ValueError",
        ),
        (_typecast_payload(441, [("a", 0, 0.01)], width=1), "ValueError"),
        ({"audio": "not base64!", "audio_format": "wav"}, "Error"),
        ({"audio_format": "wav"}, "KeyError"),
        (
            {**_typecast_payload(441, []), "words": [{"text": "a"}]},
            "KeyError",
        ),
    ],
)
def test_typecast_reference_reports_unusable_responses(payload, reason):
    hook = TypecastTimingHook()
    hook.begin_request("req")
    hook.observe_receive(payload, "req")

    error = hook.reference("req").error
    assert error is not None and error.startswith("Typecast capture failed")
    assert error.endswith(reason)


@pytest.mark.parametrize(
    ("frames", "source", "target", "expected"),
    [
        (0, 44100, 32000, 0),
        (1, 44100, 32000, 1),
        (4, 44100, 32000, 3),
        (441, 44100, 32000, 320),
        (442, 44100, 32000, 321),
        (44100, 44100, 32000, 32000),
        (1000, 32000, 32000, 1000),
    ],
)
def test_typecast_resampled_sample_count(frames, source, target, expected):
    assert resampled_samples(frames, source, target) == expected


def test_typecast_resampled_sample_count_matches_a_linear_converter():
    audioop = pytest.importorskip("audioop")
    for source, target in ((44100, 32000), (48000, 32000), (24000, 32000)):
        for frames in list(range(1, 400)) + [44101, 220500]:
            converted, _ = audioop.ratecv(
                b"\x00\x00" * frames, 2, 1, source, target, None
            )
            assert (
                resampled_samples(frames, source, target) == len(converted) // 2
            ), (frames, source, target)


def test_typecast_endpoint_follows_client_url_precedence():
    path = "/v1/text-to-speech/with-timestamps"
    assert timestamps_url({}) == "https://api.typecast.ai" + path
    assert timestamps_url({"url": "https://top.test/"}) == (
        "https://top.test" + path
    )
    assert timestamps_url(
        {"url": "https://top.test", "params": {"url": "https://nested.test/"}}
    ) == ("https://nested.test" + path)


def test_typecast_reference_rejects_shifted_ten_words():
    from .subtitle_timing import AudioFrameTiming, validate_provider_reference

    hook = TypecastTimingHook()
    hook.begin_request("req")
    hook.observe_receive(
        _typecast_payload(44100, [("Hi", 0.042, 0.2), ("you.", 0.3, 0.6)]),
        "req",
    )
    reference = hook.reference("req")
    frames = [
        AudioFrameTiming(0, 16000, 32000),
        AudioFrameTiming(500, 16000, 32000),
    ]

    def result(first_start):
        return {
            "request_id": "req",
            "words": [
                {"word": "Hi", "start_ms": first_start, "duration_ms": 158},
                {"word": " ", "start_ms": first_start + 158, "duration_ms": 0},
                {"word": "you.", "start_ms": 300, "duration_ms": 300},
            ],
        }

    valid, message = validate_provider_reference(
        "req", [result(42)], frames, reference
    )
    assert valid, message
    # A first word moved to the audio origin, dropping the provider offset.
    valid, _ = validate_provider_reference(
        "req", [result(0)], frames, reference
    )
    assert not valid


def test_typecast_hook_observes_only_the_sdk_timestamps_endpoint(monkeypatch):
    """The real SDK over local HTTP: install, capture, restore."""
    import asyncio

    pytest.importorskip("typecast")
    web = pytest.importorskip("aiohttp.web")
    from importlib import import_module

    from typecast.models import TTSRequestStream, TTSRequestWithTimestamps

    sdk = import_module("typecast.async_client")
    original = sdk.aiohttp
    body = _typecast_payload(441, [("hello", 0.001, 0.009)])

    async def scenario():
        async def timestamps(request):
            return web.json_response(body)

        async def stream(request):
            return web.Response(body=_typecast_wav(320, 32000))

        app = web.Application()
        app.router.add_post("/v1/text-to-speech/with-timestamps", timestamps)
        app.router.add_post("/v1/text-to-speech/stream", stream)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]
        url = f"http://127.0.0.1:{port}"
        fields = {"voice_id": "tc_local", "text": "hello", "model": "ssfm-v30"}
        try:
            hook = TypecastTimingHook()
            with monkeypatch.context() as scoped:
                hook.install(scoped, {"params": {"url": url}})
                assert sdk.aiohttp is not original
                hook.begin_request("req")
                async with sdk.AsyncTypecast(host=url, api_key="k") as client:
                    response = await client.text_to_speech_with_timestamps(
                        TTSRequestWithTimestamps(**fields), granularity="word"
                    )
                    chunks = [
                        chunk
                        async for chunk in client.text_to_speech_stream(
                            TTSRequestStream(**fields)
                        )
                    ]
                assert response.words[0].text == "hello"
                assert b"".join(chunks) == _typecast_wav(320, 32000)
                reference = hook.reference("req")
                assert hook.responses == [body]
                assert reference.error is None
                assert reference.pcm_bytes == 2 * 320
            assert sdk.aiohttp is original

            # Another endpoint than the configured one is not observed.
            other = TypecastTimingHook()
            with monkeypatch.context() as scoped:
                other.install(scoped, {"url": "https://api.typecast.ai"})
                other.begin_request("req")
                async with sdk.AsyncTypecast(host=url, api_key="k") as client:
                    await client.text_to_speech_with_timestamps(
                        TTSRequestWithTimestamps(**fields)
                    )
            assert other.responses == []
            assert sdk.aiohttp is original
        finally:
            await runner.cleanup()

    asyncio.run(scenario())
