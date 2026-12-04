import sys
from pathlib import Path
import asyncio
import base64
import io
import struct
import wave
import json
import threading
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from ten_runtime import AsyncExtensionTester, AsyncTenEnvTester, Data, TenError
from ten_runtime import TenErrorCode
from ten_ai_base.struct import TTS2HttpResponseEventType, TTSTextInput
from ten_ai_base.helper import PCMWriter
from ten_ai_base.helper import write_pcm_to_file
from ten_ai_base.message import TTSAudioEndReason
from ten_ai_base.tts2_http import AsyncTTS2HttpExtension

from pcm import StreamingWavToPcm16
from typecast_tts_python.config import TypecastTTSConfig
from typecast_tts_python.extension import TypecastTTSExtension
from typecast_tts_python.typecast_tts import TypecastTTSClient
from typecast import (
    TypecastError,
    UnauthorizedError,
    UnprocessableEntityError,
)
from typecast.models import TTSWithTimestampsResponse


def test_config_defaults_and_forces_wav():
    config = TypecastTTSConfig(
        params={
            "api_key": "key",
            "voice_id": "voice",
            "url": "https://example.com/",
            "output": {"audio_format": "mp3", "audio_tempo": 1.1},
        }
    )

    config.update_params()
    config.validate()

    assert config.url == "https://example.com"
    assert "url" not in config.params
    assert config.params["model"] == "ssfm-v30"
    assert config.params["output"] == {
        "audio_format": "wav",
        "audio_tempo": 1.1,
    }


@pytest.mark.parametrize("missing", ["api_key", "voice_id"])
def test_config_requires_credentials_and_voice(missing):
    params = {"api_key": "key", "voice_id": "voice"}
    params[missing] = ""
    config = TypecastTTSConfig(params=params)
    config.update_params()

    with pytest.raises(ValueError, match=missing):
        config.validate()


def test_streaming_wav_to_pcm16_strips_header_across_chunks():
    converter = StreamingWavToPcm16()
    header = b"h" * 44

    assert converter.feed(header[:20]) == b""
    assert converter.feed(header[20:] + b"\x01\x02\x03") == b"\x01\x02"
    assert converter.feed(b"\x04\x05") == b"\x03\x04"
    assert converter.feed(b"\x06") == b"\x05\x06"


def test_streaming_wav_to_pcm16_strips_header_in_single_chunk():
    converter = StreamingWavToPcm16()
    header = b"h" * 44

    assert converter.feed(header + b"\x01\x02\x03\x04") == b"\x01\x02\x03\x04"


def test_extension_flushes_dump_tail_added_during_write(tmp_path):
    output = tmp_path / "dump.pcm"
    first_write_started = threading.Event()
    release_first_write = threading.Event()
    write_count = 0

    def delayed_write(buffer, file_name):
        nonlocal write_count
        write_count += 1
        if write_count == 1:
            first_write_started.set()
            release_first_write.wait()
        write_pcm_to_file(buffer, file_name)

    async def run():
        writer = PCMWriter(str(output), buffer_size=4)
        extension = TypecastTTSExtension("test")
        extension.recorder_map = {"request-id": writer}

        async def base_finish(self, request_id, reason, log_message=None):
            await self.recorder_map[request_id].flush()

        with (
            patch(
                "ten_ai_base.helper.write_pcm_to_file",
                side_effect=delayed_write,
            ),
            patch.object(
                AsyncTTS2HttpExtension,
                "_send_audio_end_and_finish",
                base_finish,
            ),
        ):
            await writer.write(b"head")
            while not first_write_started.is_set():
                await asyncio.sleep(0)
            await writer.write(b"tail")
            flush_task = asyncio.create_task(
                extension._send_audio_end_and_finish(
                    request_id="request-id",
                    reason=TTSAudioEndReason.REQUEST_END,
                )
            )
            await asyncio.sleep(0)
            release_first_write.set()
            await flush_task

    asyncio.run(run())

    assert output.read_bytes() == b"headtail"


def test_client_empty_text_ends_without_request():
    config = TypecastTTSConfig(params={"api_key": "key", "voice_id": "voice"})
    config.update_params()
    client = TypecastTTSClient(config, MagicMock())

    async def collect():
        return [event async for event in client.get("  ", "request-id")]

    assert asyncio.run(collect()) == [(None, TTS2HttpResponseEventType.END)]


@pytest.mark.parametrize(
    ("error", "expected_event", "expected_message"),
    [
        (
            UnauthorizedError("Unauthorized: SPOKEN-WORD"),
            TTS2HttpResponseEventType.INVALID_KEY_ERROR,
            "Typecast API error: HTTP 401 unauthorized",
        ),
        (
            TypecastError("API request failed: 403, SPOKEN-WORD", 403),
            TTS2HttpResponseEventType.INVALID_KEY_ERROR,
            "Typecast API error: HTTP 403 forbidden",
        ),
        (
            TypecastError("Rate limit exceeded: SPOKEN-WORD", 429),
            TTS2HttpResponseEventType.ERROR,
            "Typecast API error: HTTP 429 rate limited",
        ),
        (
            TypecastError("API request failed: 503, SPOKEN-WORD", 503),
            TTS2HttpResponseEventType.ERROR,
            "Typecast API error: HTTP 503 server error",
        ),
        (
            TypecastError("SPOKEN-WORD"),
            TTS2HttpResponseEventType.ERROR,
            "Typecast API error (TypecastError)",
        ),
    ],
)
def test_client_maps_vendor_errors(error, expected_event, expected_message):
    """Streaming errors are reported by status, never by the vendor body."""
    config = TypecastTTSConfig(params={"api_key": "key", "voice_id": "voice"})
    config.update_params()
    ten_env = MagicMock()
    client = TypecastTTSClient(config, ten_env)

    async def failing_stream(request, chunk_size):
        raise error
        yield b""  # pragma: no cover

    mock_sdk = MagicMock()
    mock_sdk.__aenter__ = AsyncMock(return_value=mock_sdk)
    mock_sdk.__aexit__ = AsyncMock(return_value=None)
    mock_sdk.text_to_speech_stream = failing_stream

    async def collect():
        with patch(
            "typecast_tts_python.typecast_tts.AsyncTypecast",
            return_value=mock_sdk,
        ):
            return [event async for event in client.get("hello", "request-id")]

    events = asyncio.run(collect())
    assert events == [(expected_message.encode(), expected_event)]
    logged = " ".join(str(c) for c in ten_env.log_error.call_args_list)
    assert expected_message in logged
    assert "SPOKEN-WORD" not in logged


def test_client_error_that_quotes_the_response_is_not_repeated():
    """A non-API failure (e.g. validation of a malformed response) can quote
    the response; neither the log nor the emitted error may repeat it."""
    config = TypecastTTSConfig(params={"api_key": "key", "voice_id": "voice"})
    config.update_params()
    ten_env = MagicMock()
    client = TypecastTTSClient(config, ten_env)

    async def failing_stream(request, chunk_size):
        raise ValueError("input_value='SPOKEN-WORD' is not a valid alignment")
        yield b""  # pragma: no cover

    mock_sdk = MagicMock()
    mock_sdk.__aenter__ = AsyncMock(return_value=mock_sdk)
    mock_sdk.__aexit__ = AsyncMock(return_value=None)
    mock_sdk.text_to_speech_stream = failing_stream

    async def collect():
        with patch(
            "typecast_tts_python.typecast_tts.AsyncTypecast",
            return_value=mock_sdk,
        ):
            return [event async for event in client.get("hello", "request-id")]

    events = asyncio.run(collect())
    assert [event for _, event in events] == [TTS2HttpResponseEventType.ERROR]
    assert b"SPOKEN-WORD" not in events[0][0]
    assert b"ValueError" in events[0][0]
    logged = " ".join(str(c) for c in ten_env.log_error.call_args_list)
    assert "SPOKEN-WORD" not in logged


class TypecastTTSExtensionTester(AsyncExtensionTester):
    def __init__(self):
        super().__init__()
        self.audio_end_received = False
        self.received_audio_chunks = []

    async def on_start(self, ten_env: AsyncTenEnvTester) -> None:
        tts_input = TTSTextInput(
            request_id="tts_request_1",
            text="hello typecast",
            text_input_end=True,
        )
        data = Data.create("tts_text_input")
        data.set_property_from_json(None, tts_input.model_dump_json())
        await ten_env.send_data(data)
        asyncio.create_task(self._stop_on_timeout(ten_env))

    async def on_data(self, ten_env: AsyncTenEnvTester, data: Data) -> None:
        if data.get_name() == "tts_audio_end":
            data_json, _ = data.get_property_to_json()
            data_dict = json.loads(data_json)
            assert data_dict["request_id"] == "tts_request_1"
            self.audio_end_received = True
            ten_env.stop_test()

    async def on_audio_frame(self, ten_env: AsyncTenEnvTester, audio_frame):
        buf = audio_frame.lock_buf()
        try:
            self.received_audio_chunks.append(bytes(buf))
        finally:
            audio_frame.unlock_buf(buf)

    async def _stop_on_timeout(self, ten_env: AsyncTenEnvTester) -> None:
        await asyncio.sleep(10)
        ten_env.stop_test(
            TenError.create(
                error_code=TenErrorCode.ErrorCodeGeneric,
                error_message="test timeout",
            )
        )


def test_typecast_tts_extension_success():
    wav_header = b"h" * 44
    audio_chunk_1 = b"\x01\x02\x03\x04"
    audio_chunk_2 = b"\x05\x06\x07\x08"

    async def mock_text_to_speech_stream(request, chunk_size):
        assert request.text == "hello typecast"
        assert request.output.audio_format == "wav"
        assert chunk_size == 8192
        yield wav_header[:20]
        yield wav_header[20:] + audio_chunk_1
        yield audio_chunk_2

    with patch("typecast_tts_python.typecast_tts.AsyncTypecast") as mock_cls:
        mock_client = MagicMock()
        mock_client.__aenter__ = AsyncMock(return_value=mock_client)
        mock_client.__aexit__ = AsyncMock(return_value=None)
        mock_client.text_to_speech_stream = mock_text_to_speech_stream
        mock_cls.return_value = mock_client

        property_json = {
            "params": {
                "api_key": "test_api_key",
                "voice_id": "test_voice_id",
                "model": "ssfm-v30",
            }
        }

        tester = TypecastTTSExtensionTester()
        tester.set_test_mode_single(
            "typecast_tts_python", json.dumps(property_json)
        )

        err = tester.run()

    assert err is None, (
        "test_typecast_tts_extension_success err: "
        f"{err.error_message() if err else 'None'}"
    )
    assert tester.audio_end_received
    assert b"".join(tester.received_audio_chunks) == (
        audio_chunk_1 + audio_chunk_2
    )
    mock_cls.assert_called_once_with(
        host="https://api.typecast.ai",
        api_key="test_api_key",
    )
    mock_client.__aexit__.assert_awaited_once_with(None, None, None)


TYPECAST_PROPERTY = {
    "params": {
        "api_key": "test_api_key",
        "voice_id": "test_voice_id",
        "model": "ssfm-v30",
    }
}


def make_wav(pcm: bytes, rate=32000, extra_chunk=False, width=2) -> bytes:
    out = io.BytesIO()
    with wave.open(out, "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(width)
        wav.setframerate(rate)
        wav.writeframes(pcm)
    data = out.getvalue()
    if not extra_chunk:
        return data
    # A LIST chunk between "fmt " and "data", as some encoders write.
    info = b"INFOISFT\x06\x00\x00\x00tester"
    chunk = b"LIST" + struct.pack("<I", len(info)) + info
    body = data[12:36] + chunk + data[36:]
    return b"RIFF" + struct.pack("<I", 4 + len(body)) + b"WAVE" + body


def make_timestamps_response(
    pcm: bytes, words, rate=32000, extra_chunk=False, width=2
) -> TTSWithTimestampsResponse:
    return TTSWithTimestampsResponse(
        audio=base64.b64encode(
            make_wav(pcm, rate=rate, extra_chunk=extra_chunk, width=width)
        ).decode(),
        audio_format="wav",
        audio_duration=len(pcm) / 64000,
        words=[
            {"text": text, "start": start, "end": end}
            for text, start, end in words
        ],
    )


def make_mock_sdk(timestamps_responses=None, stream=None):
    mock_client = MagicMock()
    mock_client.__aenter__ = AsyncMock(return_value=mock_client)
    mock_client.__aexit__ = AsyncMock(return_value=None)
    mock_client.text_to_speech_with_timestamps = AsyncMock(
        side_effect=list(timestamps_responses or [])
    )
    if stream is not None:
        mock_client.text_to_speech_stream = MagicMock(side_effect=stream)
    else:
        mock_client.text_to_speech_stream = MagicMock(
            side_effect=AssertionError("streaming must not be used")
        )
    return mock_client


class TypecastWordsTester(AsyncExtensionTester):
    """Sends text segments of one request and records text results/audio."""

    def __init__(self, segments, metadata=None):
        super().__init__()
        self.segments = segments
        self.metadata = metadata or {}
        self.text_results = []
        self.received_audio_chunks = []
        self.frame_timestamps = []
        self.events = []
        self.data_names = []
        self.audio_end_received = False

    async def on_start(self, ten_env: AsyncTenEnvTester) -> None:
        for text, text_input_end, *segment_metadata in self.segments:
            tts_input = TTSTextInput(
                request_id="tts_request_1",
                text=text,
                text_input_end=text_input_end,
                metadata={**self.metadata, **dict(*segment_metadata)},
            )
            data = Data.create("tts_text_input")
            data.set_property_from_json(None, tts_input.model_dump_json())
            await ten_env.send_data(data)
        asyncio.create_task(self._stop_on_timeout(ten_env))

    async def on_data(self, ten_env: AsyncTenEnvTester, data: Data) -> None:
        name = data.get_name()
        self.data_names.append(name)
        if name == "tts_text_result":
            data_json, _ = data.get_property_to_json()
            self.text_results.append(json.loads(data_json))
            self.events.append("text")
        elif name == "tts_audio_end":
            self.audio_end_received = True
            ten_env.stop_test()

    async def on_audio_frame(self, ten_env: AsyncTenEnvTester, audio_frame):
        buf = audio_frame.lock_buf()
        try:
            self.received_audio_chunks.append(bytes(buf))
            self.frame_timestamps.append(audio_frame.get_timestamp())
            self.events.append("audio")
        finally:
            audio_frame.unlock_buf(buf)

    async def _stop_on_timeout(self, ten_env: AsyncTenEnvTester) -> None:
        await asyncio.sleep(10)
        ten_env.stop_test(
            TenError.create(
                error_code=TenErrorCode.ErrorCodeGeneric,
                error_message="test timeout",
            )
        )


def run_words_tester(tester, mock_client, enable_words=True):
    property_json = {**TYPECAST_PROPERTY, "enable_words": enable_words}
    with patch(
        "typecast_tts_python.typecast_tts.AsyncTypecast",
        return_value=mock_client,
    ):
        tester.set_test_mode_single(
            "typecast_tts_python", json.dumps(property_json)
        )
        err = tester.run()
    assert err is None, err.error_message() if err else ""
    assert tester.audio_end_received


def words_of(result):
    return [
        (w["word"], w["start_ms"], w["duration_ms"]) for w in result["words"]
    ]


def test_enable_words_sends_text_result_and_audio():
    pcm = bytes(range(256)) * 10
    response = make_timestamps_response(
        pcm, [("hello", 0.0, 0.25), ("typecast.", 0.3, 0.8)]
    )
    mock_client = make_mock_sdk([response])
    tester = TypecastWordsTester(
        [("hello typecast.", True)],
        metadata={"session_id": "s1", "turn_id": 3},
    )

    run_words_tester(tester, mock_client)

    mock_client.text_to_speech_stream.assert_not_called()
    request = mock_client.text_to_speech_with_timestamps.await_args.args[0]
    assert request.text == "hello typecast."
    assert request.output.audio_format == "wav"
    assert (
        mock_client.text_to_speech_with_timestamps.await_args.kwargs[
            "granularity"
        ]
        == "word"
    )

    assert len(tester.text_results) == 1
    result = tester.text_results[0]
    assert words_of(result) == [
        ("hello", 0, 250),
        (" ", 250, 0),
        ("typecast.", 300, 500),
    ]
    assert result["text"] == "hello typecast."
    assert result["start_ms"] == 0
    assert result["duration_ms"] == 800
    assert result["text_result_end"] is True
    assert result["metadata"]["session_id"] == "s1"
    assert result["metadata"]["turn_id"] == 3
    assert result["metadata"]["turn_seq_id"] == 0
    assert result["metadata"]["turn_status"] == 1
    assert b"".join(tester.received_audio_chunks) == pcm
    assert tester.events[0] == "text"


def test_enable_words_reads_wav_with_extra_header_chunks():
    pcm = bytes(range(256)) * 4
    response = make_timestamps_response(
        pcm, [("hello", 0.0, 0.01)], extra_chunk=True
    )
    tester = TypecastWordsTester([("hello", True)])

    run_words_tester(tester, make_mock_sdk([response]))

    assert b"".join(tester.received_audio_chunks) == pcm
    assert len(tester.text_results) == 1


def test_enable_words_converts_44k_audio_to_the_stream_rate():
    # The timestamps endpoint returns 44.1 kHz; one second of it must play as
    # one second at 32 kHz, and the next segment's words start after it.
    one_second_44k = b"\x10\x00" * 44100
    mock_client = make_mock_sdk(
        [
            make_timestamps_response(
                one_second_44k, [("hello", 0.0, 0.4)], rate=44100
            ),
            make_timestamps_response(
                b"\x10\x00" * 3200, [("world.", 0.0, 0.1)], rate=32000
            ),
        ]
    )
    tester = TypecastWordsTester([("hello", False), ("world.", True)])

    run_words_tester(tester, mock_client)

    audio = b"".join(tester.received_audio_chunks)
    assert abs(len(audio) - 2 * (32000 + 3200)) <= 8
    assert tester.text_results[1]["words"][1]["word"] == "world."
    assert tester.text_results[1]["words"][1]["start_ms"] == 1000


def test_enable_words_refuses_audio_that_is_not_16_bit():
    pcm = bytes(range(256)) * 4
    response = make_timestamps_response(pcm, [("hello", 0.0, 0.01)], width=1)
    tester = TypecastWordsTester([("hello", True)])

    run_words_tester(tester, make_mock_sdk([response]))

    assert "error" in tester.data_names
    assert tester.received_audio_chunks == []
    assert tester.text_results == []


def test_enable_words_offsets_later_segments_of_a_request():
    # 32000 bytes of PCM16 mono at 32 kHz is 500 ms of audio.
    pcm_1 = b"\x01\x00" * 16000
    pcm_2 = b"\x02\x00" * 8000
    mock_client = make_mock_sdk(
        [
            make_timestamps_response(pcm_1, [("hello", 0.0, 0.4)]),
            make_timestamps_response(pcm_2, [("world.", 0.1, 0.25)]),
        ]
    )
    tester = TypecastWordsTester([("hello", False), ("world.", True)])

    run_words_tester(tester, mock_client)

    assert len(tester.text_results) == 2
    first, second = tester.text_results
    assert words_of(first) == [("hello", 0, 400)]
    assert words_of(second) == [(" ", 400, 0), ("world.", 600, 150)]
    assert first["text"] + second["text"] == "hello world."
    assert second["start_ms"] == 400
    assert second["duration_ms"] == 350
    assert [r["metadata"]["turn_seq_id"] for r in tester.text_results] == [
        0,
        1,
    ]
    assert [r["metadata"]["turn_status"] for r in tester.text_results] == [
        0,
        1,
    ]
    assert [r["text_result_end"] for r in tester.text_results] == [
        False,
        True,
    ]
    assert b"".join(tester.received_audio_chunks) == pcm_1 + pcm_2
    # Frames carry the same request clock as the words: 8192-byte chunks
    # are 128 ms, and the second segment starts at 500 ms.
    assert tester.frame_timestamps == [0, 128, 256, 384, 500, 628]


class TypecastTwoRequestsTester(TypecastWordsTester):
    """Sends a second request once the first one's audio has ended."""

    def __init__(self, requests):
        super().__init__([])
        self.requests = requests
        self.frame_request_ids = []

    async def on_start(self, ten_env: AsyncTenEnvTester) -> None:
        await self._send(ten_env, 0)
        asyncio.create_task(self._stop_on_timeout(ten_env))

    async def _send(self, ten_env, index) -> None:
        request_id, text = self.requests[index]
        tts_input = TTSTextInput(
            request_id=request_id, text=text, text_input_end=True
        )
        data = Data.create("tts_text_input")
        data.set_property_from_json(None, tts_input.model_dump_json())
        await ten_env.send_data(data)

    async def on_data(self, ten_env: AsyncTenEnvTester, data: Data) -> None:
        if data.get_name() != "tts_audio_end":
            await super().on_data(ten_env, data)
            return
        data_json, _ = data.get_property_to_json()
        if json.loads(data_json)["request_id"] == self.requests[0][0]:
            self.frame_request_ids.append(len(self.frame_timestamps))
            await self._send(ten_env, 1)
            return
        await super().on_data(ten_env, data)


def test_enable_words_frame_clock_restarts_for_each_request():
    pcm = b"\x01\x00" * 8192
    mock_client = make_mock_sdk(
        [
            make_timestamps_response(pcm, [("one.", 0.0, 0.1)]),
            make_timestamps_response(pcm, [("two.", 0.0, 0.1)]),
        ]
    )
    tester = TypecastTwoRequestsTester(
        [("tts_request_1", "one."), ("tts_request_2", "two.")]
    )

    run_words_tester(tester, mock_client)

    # 16384 bytes per request: two 128 ms frames, each request from 0.
    assert tester.frame_request_ids == [2]
    assert tester.frame_timestamps == [0, 128, 0, 128]
    assert [r["words"][0]["start_ms"] for r in tester.text_results] == [0, 0]


def test_enable_words_offset_does_not_drift_across_segments():
    # 1031 samples at 32 kHz last 32.21875 ms. Truncating each segment to
    # whole ms before adding would put the fifth segment at 128 ms; the
    # audio before it lasts 128.875 ms.
    segment = b"\x01\x00" * 1031
    texts = ["one", "two", "three", "four", "five."]
    mock_client = make_mock_sdk(
        [make_timestamps_response(segment, [(t, 0.0, 0.01)]) for t in texts]
    )
    tester = TypecastWordsTester(
        [(text, index == len(texts) - 1) for index, text in enumerate(texts)]
    )

    run_words_tester(tester, mock_client)

    starts = [result["words"][-1]["start_ms"] for result in tester.text_results]
    assert starts == [0, 32, 64, 97, 129]
    assert len(b"".join(tester.received_audio_chunks)) == 5 * len(segment)


def test_enable_words_empty_final_segment_closes_transcript():
    pcm = b"\x01\x00" * 100
    mock_client = make_mock_sdk(
        [make_timestamps_response(pcm, [("hello", 0.0, 0.004)])]
    )
    tester = TypecastWordsTester([("hello", False), ("", True)])

    run_words_tester(tester, mock_client)

    assert mock_client.text_to_speech_with_timestamps.await_count == 1
    assert len(tester.text_results) == 2
    last = tester.text_results[-1]
    assert last["text"] == ""
    assert last["words"] == []
    assert last["text_result_end"] is True
    assert last["metadata"]["turn_status"] == 1
    assert tester.text_results[0]["text_result_end"] is False


def test_enable_words_false_streams_without_text_result():
    # 200 ms of PCM per chunk.
    pcm = b"\x01\x02" * 6400

    def stream(request, chunk_size):
        async def gen():
            yield b"h" * 44 + pcm
            yield pcm

        return gen()

    mock_client = make_mock_sdk(stream=stream)
    tester = TypecastWordsTester([("hello typecast", True)])

    run_words_tester(tester, mock_client, enable_words=False)

    mock_client.text_to_speech_stream.assert_called_once()
    mock_client.text_to_speech_with_timestamps.assert_not_called()
    assert tester.text_results == []
    assert b"".join(tester.received_audio_chunks) == pcm + pcm
    # Without word timestamps the frames keep the default timestamp.
    assert tester.frame_timestamps == [0, 0]


def test_enable_words_is_not_sent_to_typecast():
    config = TypecastTTSConfig.model_validate_json(
        json.dumps({**TYPECAST_PROPERTY, "enable_words": True})
    )
    config.update_params()
    config.validate()

    assert config.enable_words is True
    assert "enable_words" not in config.params

    mock_client = make_mock_sdk(
        [make_timestamps_response(b"\x01\x00", [("hi", 0.0, 0.0)])]
    )
    client = TypecastTTSClient(config, MagicMock())

    async def collect():
        with patch(
            "typecast_tts_python.typecast_tts.AsyncTypecast",
            return_value=mock_client,
        ):
            return [event async for event in client.get("hi", "request-id")]

    events = asyncio.run(collect())
    assert events[-1] == (None, TTS2HttpResponseEventType.END)
    request = mock_client.text_to_speech_with_timestamps.await_args.args[0]
    assert "enable_words" not in request.model_dump()


def test_enable_words_vendor_error_does_not_repeat_the_response_body():
    """An HTTP 422 echoes the request text; the timestamps path must report
    the status alone, in both the log and the emitted error."""
    config = TypecastTTSConfig(
        params={"api_key": "key", "voice_id": "voice"}, enable_words=True
    )
    config.update_params()
    ten_env = MagicMock()
    client = TypecastTTSClient(config, ten_env)
    mock_client = make_mock_sdk(
        [
            UnprocessableEntityError(
                "Validation error: {'input': 'SPOKEN-WORD is too long'}"
            )
        ]
    )

    async def collect():
        with patch(
            "typecast_tts_python.typecast_tts.AsyncTypecast",
            return_value=mock_client,
        ):
            return [
                event async for event in client.get("SPOKEN-WORD", "request-id")
            ]

    events = asyncio.run(collect())
    assert events == [
        (
            b"Typecast API error: HTTP 422 unprocessable request",
            TTS2HttpResponseEventType.ERROR,
        )
    ]
    logged = " ".join(
        str(c)
        for method in (ten_env.log_error, ten_env.log_warn, ten_env.log_info)
        for c in method.call_args_list
    )
    assert "HTTP 422" in logged
    assert "SPOKEN-WORD" not in logged


def test_enable_words_echoes_the_callers_sequence_ids():
    # The caller numbered 1 and 3 itself (text kept out of speech), so the
    # spoken segments are 0, 2 and 4 and the closing segment is 5.
    mock_client = make_mock_sdk(
        [
            make_timestamps_response(b"\x01\x00" * 100, [(text, 0.0, 0.001)])
            for text in ("First.", "Second.", "Third.")
        ]
    )
    tester = TypecastWordsTester(
        [
            ("First.", False, {"turn_seq_id": 0}),
            ("Second.", False, {"turn_seq_id": 2}),
            ("Third.", False, {"turn_seq_id": 4}),
            ("", True, {"turn_seq_id": 5}),
        ],
        metadata={"turn_id": 7},
    )

    run_words_tester(tester, mock_client)

    assert [
        (r["metadata"]["turn_seq_id"], r["metadata"]["turn_status"])
        for r in tester.text_results
    ] == [(0, 0), (2, 0), (4, 0), (5, 1)]
    assert [r["text_result_end"] for r in tester.text_results] == [
        False,
        False,
        False,
        True,
    ]
    assert all(r["metadata"]["turn_id"] == 7 for r in tester.text_results)


def test_enable_words_blank_segment_keeps_the_sequence_contiguous():
    # A blank segment produces no audio, but its ID still gets a result, or
    # a caller ordering results by ID would wait for it.
    mock_client = make_mock_sdk(
        [
            make_timestamps_response(b"\x01\x00" * 100, [(text, 0.0, 0.001)])
            for text in ("one", "two.")
        ]
    )
    tester = TypecastWordsTester(
        [
            ("one", False, {"turn_seq_id": 0}),
            (" ", False, {"turn_seq_id": 1}),
            ("two.", True, {"turn_seq_id": 2}),
        ]
    )

    run_words_tester(tester, mock_client)

    assert mock_client.text_to_speech_with_timestamps.await_count == 2
    assert [r["metadata"]["turn_seq_id"] for r in tester.text_results] == [
        0,
        1,
        2,
    ]
    assert tester.text_results[1]["words"] == []
    assert tester.text_results[1]["text_result_end"] is False


class TypecastFlushTester(TypecastWordsTester):
    """Flushes while the first request's synthesis is stalled, then sends a
    second request, which must not wait for the stalled one."""

    def __init__(self, first_request_started: threading.Event):
        super().__init__([])
        self.first_request_started = first_request_started
        self.flush_end_received = False
        self.audio_end_request_ids = []

    async def _send_text(self, ten_env, request_id, text) -> None:
        tts_input = TTSTextInput(
            request_id=request_id, text=text, text_input_end=True
        )
        data = Data.create("tts_text_input")
        data.set_property_from_json(None, tts_input.model_dump_json())
        await ten_env.send_data(data)

    async def on_start(self, ten_env: AsyncTenEnvTester) -> None:
        asyncio.create_task(self._stop_on_timeout(ten_env))
        await self._send_text(ten_env, "tts_request_1", "stalled.")
        await asyncio.get_running_loop().run_in_executor(
            None, self.first_request_started.wait, 5
        )
        flush = Data.create("tts_flush")
        flush.set_property_from_json(
            None, json.dumps({"flush_id": "flush_1", "metadata": {}})
        )
        await ten_env.send_data(flush)

    async def on_data(self, ten_env: AsyncTenEnvTester, data: Data) -> None:
        name = data.get_name()
        self.data_names.append(name)
        if name == "tts_flush_end":
            self.flush_end_received = True
            await self._send_text(ten_env, "tts_request_2", "next.")
        elif name == "tts_text_result":
            data_json, _ = data.get_property_to_json()
            self.text_results.append(json.loads(data_json))
        elif name == "tts_audio_end":
            data_json, _ = data.get_property_to_json()
            request_id = json.loads(data_json)["request_id"]
            self.audio_end_request_ids.append(request_id)
            if request_id == "tts_request_2":
                self.audio_end_received = True
                ten_env.stop_test()


def test_enable_words_flush_cancels_the_request_in_flight():
    first_request_started = threading.Event()
    first_request_cancelled = threading.Event()
    response = make_timestamps_response(
        b"\x01\x00" * 100, [("next.", 0.0, 0.001)]
    )

    async def text_to_speech_with_timestamps(request, granularity):
        if request.text == "stalled.":
            first_request_started.set()
            try:
                # Typecast holds the request open far past the test timeout.
                await asyncio.sleep(300)
            except asyncio.CancelledError:
                first_request_cancelled.set()
                raise
        return response

    mock_client = make_mock_sdk()
    mock_client.text_to_speech_with_timestamps = AsyncMock(
        side_effect=text_to_speech_with_timestamps
    )
    tester = TypecastFlushTester(first_request_started)

    run_words_tester(tester, mock_client)

    assert first_request_cancelled.is_set()
    assert tester.flush_end_received
    assert tester.audio_end_request_ids[-1] == "tts_request_2"
    assert [r["request_id"] for r in tester.text_results] == ["tts_request_2"]
    assert b"".join(tester.received_audio_chunks) == b"\x01\x00" * 100


if __name__ == "__main__":
    test_streaming_wav_to_pcm16_strips_header_across_chunks()
    test_streaming_wav_to_pcm16_strips_header_in_single_chunk()
