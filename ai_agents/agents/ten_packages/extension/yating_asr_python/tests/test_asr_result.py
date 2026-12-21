import pytest
from unittest.mock import MagicMock

from .mock import make_extension


@pytest.mark.asyncio
async def test_maps_partial_final_confidence_words_and_session_metadata():
    extension, _ = make_extension()
    extension.metadata = {"session_id": "session-123", "trace_id": "trace-1"}
    extension.audio_timeline.add_user_audio(2000)

    await extension._on_vendor_event(
        {
            "pipe": {
                "asr_state": "utterance_begin",
                "asr_sentence": "南投縣",
                "asr_final": False,
                "asr_begin_time": 0.25,
                "asr_end_time": 0.75,
            }
        },
        extension._connection_epoch,
    )
    await extension._on_vendor_event(
        {
            "pipe": {
                "asr_sentence": "南投縣有二十七本鄉土教材",
                "asr_final": True,
                "asr_confidence": 0.91,
                "asr_begin_time": 0.25,
                "asr_end_time": 1.25,
                "asr_word_time_stamp": [
                    {"word": "南投縣", "begin_time": 0.25, "end_time": 0.75},
                    {
                        "word": "鄉土教材",
                        "begin_time": 0.8,
                        "end_time": 1.25,
                    },
                ],
            }
        },
        extension._connection_epoch,
    )

    results = [
        call.args[0] for call in extension.send_asr_result.await_args_list
    ]
    assert [(result.text, result.final) for result in results] == [
        ("南投縣", False),
        ("南投縣有二十七本鄉土教材", True),
    ]
    final = results[-1]
    assert (final.start_ms, final.duration_ms, final.language) == (
        250,
        1000,
        "zh-TW",
    )
    assert final.metadata["session_id"] == "session-123"
    assert final.metadata["asr_info"] == {
        "vendor": "yating",
        "pipeline": "asr-zh-tw-std",
        "locked": False,
        "confidence": 0.91,
    }
    assert [(word.word, word.stable) for word in final.words] == [
        ("南投縣", True),
        ("鄉土教材", True),
    ]


@pytest.mark.asyncio
async def test_deduplicates_identical_partial_and_final_events():
    extension, _ = make_extension()
    extension.audio_timeline.add_user_audio(1000)
    partial = {"pipe": {"asr_sentence": "仝款", "asr_final": False}}
    final = {"pipe": {"asr_sentence": "仝款", "asr_final": True}}
    for _ in range(2):
        await extension._on_vendor_event(partial, extension._connection_epoch)
    for _ in range(2):
        await extension._on_vendor_event(final, extension._connection_epoch)
    assert extension.send_asr_result.await_count == 2


@pytest.mark.asyncio
async def test_clamps_vendor_timestamps_just_beyond_pcm_duration():
    extension, _ = make_extension()
    extension.audio_timeline.add_user_audio(101_947)
    extension.audio_timeline.error_cb = MagicMock()

    await extension._on_vendor_event(
        {
            "pipe": {
                "asr_sentence": "南投鄉土教材",
                "asr_final": True,
                "asr_begin_time": 100.0,
                "asr_end_time": 102.010,
                "asr_word_time_stamp": [
                    {
                        "word": "教材",
                        "begin_time": 101.0,
                        "end_time": 101.968,
                    }
                ],
            }
        },
        extension._connection_epoch,
    )

    result = extension.send_asr_result.await_args.args[0]
    assert (result.start_ms, result.duration_ms) == (100_000, 1_947)
    assert (result.words[0].start_ms, result.words[0].duration_ms) == (
        101_000,
        947,
    )
    extension.audio_timeline.error_cb.assert_not_called()
