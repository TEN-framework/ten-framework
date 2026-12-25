import sys
import struct
from pathlib import Path
import asyncio
import base64
import io
import wave
import json
import threading
from datetime import datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from ten_runtime import AsyncExtensionTester, AsyncTenEnvTester, Data, TenError
from ten_runtime import TenErrorCode
from ten_ai_base.struct import TTS2HttpResponseEventType, TTSTextInput
from ten_ai_base.helper import PCMWriter
from ten_ai_base.helper import write_pcm_to_file
from ten_ai_base.message import TTSAudioEndReason
from ten_ai_base.tts2_http import AsyncTTS2HttpExtension
from ten_ai_base.tts2 import RequestState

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

WAV_HEADER = (
    b"RIFF"
    + b"\xff" * 4
    + b"WAVEfmt "
    + struct.pack("<IHHIIHH", 16, 1, 1, 32000, 64000, 2, 16)
    + b"data"
    + b"\xff" * 4
)


def test_config_defaults_and_forces_wav():
    config = TypecastTTSConfig(
        params={
            "api_key": "key",
            "voice_id": "voice",
            "url": "https://example.com/",
            "output": {
                "audio_format": "mp3",
                "audio_tempo": 1.1,
                "remove_silence_ms": 0,
            },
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
        "remove_silence_ms": 0,
    }


@pytest.mark.parametrize("missing", ["api_key", "voice_id"])
def test_config_requires_credentials_and_voice(missing):
    params = {"api_key": "key", "voice_id": "voice"}
    params[missing] = ""
    config = TypecastTTSConfig(params=params)
    config.update_params()

    with pytest.raises(ValueError, match=missing):
        config.validate()


@pytest.mark.parametrize("value", [-1, 1001, True, False, 1.5, "0"])
def test_config_rejects_invalid_silence(value):
    config = TypecastTTSConfig(
        params={
            "api_key": "key",
            "voice_id": "voice",
            "output": {"remove_silence_ms": value},
        }
    )
    config.update_params()
    with pytest.raises(ValueError, match="remove_silence_ms"):
        config.validate()


@pytest.mark.parametrize(
    "output",
    [
        {},
        {"remove_silence_ms": None},
        {"remove_silence_ms": 0},
        {"remove_silence_ms": 1000},
    ],
)
def test_config_accepts_silence_bounds_and_omission(output):
    config = TypecastTTSConfig(
        params={
            "api_key": "key",
            "voice_id": "voice",
            "output": output.copy(),
        }
    )
    config.update_params()
    config.validate()
    assert config.params["output"] == {**output, "audio_format": "wav"}


@pytest.mark.parametrize("late_chunk", [False, True])
@pytest.mark.parametrize("dump", [False, True, "existing"])
@pytest.mark.parametrize(
    "phase",
    [
        "first_byte",
        "start",
        "start_sent",
        "ttfb",
        "audio",
        "next_byte",
        "end",
        "finish",
    ],
)
def test_real_flush_at_emission_boundaries_recovers(
    late_chunk, dump, phase, tmp_path
):
    previous = b"\x11\x22" * 50 if dump == "existing" else b""
    previous_recovery = b"\x33\x44" * 75 if dump == "existing" else b""
    if dump == "existing":
        (tmp_path / "typecast_dump_first.pcm").write_bytes(previous)
        (tmp_path / "typecast_dump_recovery.pcm").write_bytes(previous_recovery)

    async def run():
        waiting = asyncio.Event()
        release = asyncio.Event()
        closed = asyncio.Event()
        recovered = asyncio.Event()
        cancelled = asyncio.Event()
        terminal = phase in ("end", "finish")
        events = []
        now = datetime(2026, 1, 1)
        env = MagicMock()

        async def send_data(data):
            body, _ = data.get_property_to_json()
            payload = json.loads(body)
            if extension.current_request_id == "first" and not waiting.is_set():
                if (
                    (
                        phase in ("start", "start_sent")
                        and data.get_name() == "tts_audio_start"
                    )
                    or (phase == "end" and data.get_name() == "tts_audio_end")
                    or (
                        phase == "ttfb"
                        and data.get_name() == "metrics"
                        and extension.request_ts is not None
                    )
                ):
                    if phase == "start_sent":
                        events.append((data.get_name(), payload))
                    waiting.set()
                    await release.wait()
                    if phase == "start_sent":
                        return
            if data.get_name() != "metrics":
                events.append((data.get_name(), payload))

        async def send_audio(frame):
            if phase == "audio" and extension.current_request_id == "first":
                waiting.set()
                await release.wait()
            buffer = frame.lock_buf()
            try:
                events.append(("pcm", bytes(buffer)))
            finally:
                frame.unlock_buf(buffer)

        env.send_data = AsyncMock(side_effect=send_data)
        env.send_audio_frame = AsyncMock(side_effect=send_audio)
        extension = TypecastTTSExtension("test")
        extension.ten_env = env
        extension.config = TypecastTTSConfig(
            dump=bool(dump),
            dump_path=str(tmp_path),
            params={"api_key": "key", "voice_id": "voice"},
        )
        extension.config.update_params()
        extension.config.validate()
        extension.client = TypecastTTSClient(extension.config, env)
        cancel_task = extension._cancel_current_task
        finish_request = extension.finish_request

        async def cancel_current_task():
            await cancel_task()
            if phase in ("start", "start_sent"):
                assert extension.request_ts == datetime(2026, 1, 1)
            cancelled.set()

        async def finish(*args, **kwargs):
            if (
                phase == "finish"
                and kwargs.get("request_id") == "first"
                and not waiting.is_set()
            ):
                waiting.set()
                await release.wait()
            await finish_request(*args, **kwargs)
            if kwargs.get("request_id") == "recovery":
                recovered.set()

        extension._cancel_current_task = cancel_current_task
        extension.finish_request = finish
        sdk = MagicMock()
        sdk.__aenter__ = AsyncMock(return_value=sdk)
        sdk.__aexit__ = AsyncMock()

        async def stream(request, chunk_size):
            nonlocal now
            assert chunk_size == extension.config.chunk_size
            if request.text == "first":
                try:
                    if phase != "first_byte":
                        # Exceed the dump writer's buffer while frame emission stalls.
                        samples = 40000 if phase == "audio" else 3200
                        yield WAV_HEADER + b"\x05\x06" * samples
                    now += timedelta(milliseconds=275)
                    if terminal:
                        return
                    waiting.set()
                    await release.wait()
                except asyncio.CancelledError:
                    if not late_chunk:
                        raise
                    yield (
                        WAV_HEADER if phase == "first_byte" else b""
                    ) + b"\x09\x09" * 3200
                finally:
                    closed.set()
                return
            assert closed.is_set()
            yield WAV_HEADER + b"\x01\x02" * 3200
            now += timedelta(milliseconds=275)

        async def input_data(name, payload):
            data = Data.create(name)
            data.set_property_from_json(None, json.dumps(payload))
            await extension.on_data(env, data)

        sdk.text_to_speech_stream = stream
        with patch(
            "typecast_tts_python.typecast_tts.AsyncTypecast", return_value=sdk
        ), patch("ten_ai_base.tts2_http.datetime") as clock, patch(
            "ten_ai_base.tts2_http.time",
            MagicMock(
                monotonic=lambda: now.timestamp(), time=lambda: now.timestamp()
            ),
        ), patch(
            "typecast_tts_python.typecast_tts.monotonic_ns",
            side_effect=lambda: int(
                (now - datetime(2026, 1, 1)).total_seconds() * 1_000_000_000
            ),
        ):
            clock.now.side_effect = lambda: now
            loop = asyncio.create_task(extension._process_input_queue(env))
            try:
                await input_data(
                    "tts_text_input",
                    {
                        "request_id": "first",
                        "text": "first",
                        "text_input_end": True,
                    },
                )
                await asyncio.wait_for(waiting.wait(), 1)
                if not terminal:
                    now += timedelta(milliseconds=125)
                flush = asyncio.create_task(
                    input_data("tts_flush", {"flush_id": "flush-first"})
                )
                if terminal:
                    await asyncio.wait_for(cancelled.wait(), 1)
                    assert not flush.done()
                    release.set()
                await asyncio.wait_for(flush, 1)
                if phase in ("start", "start_sent"):
                    await asyncio.wait_for(closed.wait(), 1)
                    assert extension.request_ts == datetime(2026, 1, 1)
                prefix = []
                if phase != "first_byte":
                    if phase != "start":
                        prefix.append("tts_audio_start")
                    if phase == "next_byte" or terminal:
                        prefix.append("pcm")
                    prefix.append("tts_audio_end")
                    end = events[-2][1]
                    assert end["request_id"] == "first"
                    assert (
                        end["reason"]
                        == (
                            TTSAudioEndReason.REQUEST_END
                            if terminal
                            else TTSAudioEndReason.INTERRUPTED
                        ).value
                    )
                    assert end["request_total_audio_duration_ms"] == (
                        100 if phase == "next_byte" or terminal else 0
                    )
                    assert end["request_event_interval_ms"] == (
                        275
                        if terminal
                        else 400 if phase == "next_byte" else 125
                    )
                prefix.append("tts_flush_end")
                assert [name for name, _ in events] == prefix
                assert events[-1][1]["flush_id"] == "flush-first"
                if phase == "next_byte" or terminal:
                    assert events[1][1] == b"\x05\x06" * 3200
                if dump:
                    output = tmp_path / "typecast_dump_first.pcm"
                    assert (
                        output.read_bytes() if output.exists() else b""
                    ) == previous + b"".join(
                        body for name, body in events if name == "pcm"
                    )
                if phase in ("start", "start_sent"):
                    # A repeated flush must not emit a second terminal event.
                    await input_data("tts_flush", {"flush_id": "flush-again"})
                    assert [name for name, _ in events] == prefix + [
                        "tts_flush_end"
                    ]
                events.clear()
                await input_data(
                    "tts_text_input",
                    {
                        "request_id": "recovery",
                        "text": "recovery",
                        "text_input_end": True,
                    },
                )
                # Recovery must finish without releasing the stalled stream.
                await asyncio.wait_for(recovered.wait(), 1)
                assert release.is_set() == terminal
                assert closed.is_set()
                assert [name for name, _ in events] == [
                    "tts_audio_start",
                    "pcm",
                    "tts_audio_end",
                ]
                assert events[0][1]["request_id"] == "recovery"
                assert events[1][1] == b"\x01\x02" * 3200
                end = events[2][1]
                assert end["request_id"] == "recovery"
                assert end["reason"] == TTSAudioEndReason.REQUEST_END.value
                assert end["request_total_audio_duration_ms"] == 100
                assert end["request_event_interval_ms"] == 275
                assert "first" not in extension.request_states
                assert extension._processing_request_id is None
                if dump:
                    assert (
                        tmp_path / "typecast_dump_recovery.pcm"
                    ).read_bytes() == previous_recovery + events[1][1]
            finally:
                release.set()
                await extension.input_queue.put(None)
                loop.cancel()
                await asyncio.gather(loop, return_exceptions=True)
                await extension.client.clean()

    asyncio.run(run())


def test_appended_text_finishes_before_buffered_request(tmp_path):
    async def run():
        waiting, release, completed = (asyncio.Event() for _ in range(3))
        events, calls, closed = [], [], []
        metrics = []
        now = datetime(2026, 1, 1)
        env = MagicMock()

        async def send_data(data):
            body, _ = data.get_property_to_json()
            if data.get_name() == "metrics":
                metrics.append(json.loads(body)["metrics"])
            else:
                events.append((data.get_name(), json.loads(body)))

        async def send_audio(frame):
            buffer = frame.lock_buf()
            try:
                events.append(("pcm", bytes(buffer)))
            finally:
                frame.unlock_buf(buffer)

        env.send_data = AsyncMock(side_effect=send_data)
        env.send_audio_frame = AsyncMock(side_effect=send_audio)
        extension = TypecastTTSExtension("test")
        extension.ten_env = env
        extension.config = TypecastTTSConfig(
            dump=True,
            dump_path=str(tmp_path),
            params={"api_key": "key", "voice_id": "voice"},
        )
        extension.config.update_params()
        extension.config.validate()
        extension.client = TypecastTTSClient(extension.config, env)
        finish_request = extension.finish_request

        async def finish(*args, **kwargs):
            await finish_request(*args, **kwargs)
            if kwargs.get("request_id") == "buffered":
                completed.set()

        extension.finish_request = finish
        sdk = MagicMock()
        sdk.__aenter__ = AsyncMock(return_value=sdk)
        sdk.__aexit__ = AsyncMock()
        pcm = {
            "part1": b"\x01\x02" * 3200,
            "part2": b"\x03\x04" * 1600,
            "buffered": b"\x05\x06" * 6400,
        }

        async def stream(request, chunk_size):
            nonlocal now
            assert chunk_size == extension.config.chunk_size
            assert calls == closed  # Prior segment's SDK stream is closed.
            calls.append(request.text)
            try:
                yield WAV_HEADER + pcm[request.text]
                now += timedelta(milliseconds=100)
                if request.text == "part1":
                    waiting.set()
                    await release.wait()
                elif request.text == "part2":
                    now += timedelta(milliseconds=50)
            finally:
                closed.append(request.text)

        async def enqueue(request_id, text, final):
            data = Data.create("tts_text_input")
            data.set_property_from_json(
                None,
                json.dumps(
                    {
                        "request_id": request_id,
                        "text": text,
                        "text_input_end": final,
                    }
                ),
            )
            await extension.on_data(env, data)

        sdk.text_to_speech_stream = stream
        with patch(
            "typecast_tts_python.typecast_tts.AsyncTypecast", return_value=sdk
        ), patch("ten_ai_base.tts2_http.datetime") as clock, patch(
            "ten_ai_base.tts2_http.time",
            MagicMock(
                monotonic=lambda: now.timestamp(), time=lambda: now.timestamp()
            ),
        ), patch(
            "typecast_tts_python.typecast_tts.monotonic_ns",
            side_effect=lambda: int(
                (now - datetime(2026, 1, 1)).total_seconds() * 1_000_000_000
            ),
        ):
            clock.now.side_effect = lambda: now
            loop = asyncio.create_task(extension._process_input_queue(env))
            try:
                await enqueue("first", "part1", False)
                await asyncio.wait_for(waiting.wait(), 1)
                assert [name for name, _ in events] == [
                    "tts_audio_start",
                    "pcm",
                ]
                await enqueue("buffered", "buffered", True)
                await enqueue("first", "part2", True)
                release.set()
                await asyncio.wait_for(completed.wait(), 1)
                assert calls == closed == ["part1", "part2", "buffered"]
                assert [name for name, _ in events] == [
                    "tts_audio_start",
                    "pcm",
                    "pcm",
                    "tts_audio_end",
                    "tts_audio_start",
                    "pcm",
                    "tts_audio_end",
                ]
                for start, end, request_id, duration, interval in (
                    (0, 3, "first", 150, 250),
                    (4, 6, "buffered", 200, 100),
                ):
                    assert events[start][1]["request_id"] == request_id
                    payload = events[end][1]
                    assert payload["request_id"] == request_id
                    assert (
                        payload["reason"] == TTSAudioEndReason.REQUEST_END.value
                    )
                    assert (
                        payload["request_total_audio_duration_ms"] == duration
                    )
                    assert payload["request_event_interval_ms"] == interval
                assert [body for name, body in events if name == "pcm"] == list(
                    pcm.values()
                )
                assert (
                    tmp_path / "typecast_dump_first.pcm"
                ).read_bytes() == pcm["part1"] + pcm["part2"]
                assert (
                    tmp_path / "typecast_dump_buffered.pcm"
                ).read_bytes() == pcm["buffered"]
                assert not extension._pending_messages
                assert extension._processing_request_id is None
                # Appended text remains one logical request, including TTFB.
                assert [m["ttfb"] for m in metrics if "ttfb" in m] == [0, 0]
                usage = [m for m in metrics if "output_characters" in m]
                assert [m["output_characters"] for m in usage] == [10, 8]
                assert [m["recv_audio_duration"] for m in usage] == [150, 200]
                assert [m["total_output_characters"] for m in usage] == [10, 18]
                assert [m["total_recv_audio_duration"] for m in usage] == [
                    150,
                    350,
                ]
                assert extension.output_characters == 0
                assert extension.recv_audio_chunks_len == 0
            finally:
                release.set()
                await extension.input_queue.put(None)
                loop.cancel()
                await asyncio.gather(loop, return_exceptions=True)
                await extension.client.clean()

    asyncio.run(run())


@pytest.mark.parametrize("scenario", ["success", "error", "flush", "empty"])
def test_extension_audio_accounting_and_recovery(scenario, tmp_path):
    async def run():
        events = []
        metrics = []
        now = datetime(2026, 1, 1)
        env = MagicMock()

        async def send_data(data):
            body, _ = data.get_property_to_json()
            if data.get_name() == "metrics":
                metrics.append(json.loads(body)["metrics"])
            else:
                events.append((data.get_name(), json.loads(body)))

        async def send_audio(frame):
            buffer = frame.lock_buf()
            try:
                events.append(("pcm", bytes(buffer)))
            finally:
                frame.unlock_buf(buffer)
            assert frame.get_sample_rate() == 32000
            assert frame.get_bytes_per_sample() == 2
            assert frame.get_number_of_channels() == 1

        env.send_data = AsyncMock(side_effect=send_data)
        env.send_audio_frame = AsyncMock(side_effect=send_audio)
        extension = TypecastTTSExtension("test")
        extension.ten_env = env
        extension.config = TypecastTTSConfig(
            dump=True,
            dump_path=str(tmp_path),
            params={
                "api_key": "key",
                "voice_id": "voice",
                "output": {"remove_silence_ms": 0},
            },
        )
        extension.config.update_params()
        extension.config.validate()
        extension.client = TypecastTTSClient(extension.config, env)
        sdk = MagicMock()
        sdk.__aenter__ = AsyncMock(return_value=sdk)
        sdk.__aexit__ = AsyncMock()

        async def stream(request, chunk_size):
            nonlocal now
            assert request.output.remove_silence_ms == 0
            assert chunk_size == 8192
            mode = scenario if request.text == "first" else "success"
            if mode == "empty":
                return
            now += timedelta(milliseconds=100)
            yield WAV_HEADER[:20]
            yield WAV_HEADER[20:] + b"\x01\x02" * 3200
            now += timedelta(milliseconds=275)
            if mode == "error":
                raise TypecastError("temporary failure", 500)
            if mode == "flush":
                await extension.cancel_tts()
            # A late chunk after cancellation must not become a PCM frame.
            yield b"\x03\x04" * 1600

        sdk.text_to_speech_stream = stream
        with patch(
            "typecast_tts_python.typecast_tts.AsyncTypecast", return_value=sdk
        ), patch("ten_ai_base.tts2_http.datetime") as clock, patch(
            "ten_ai_base.tts2_http.time",
            MagicMock(
                monotonic=lambda: now.timestamp(), time=lambda: now.timestamp()
            ),
        ), patch(
            "typecast_tts_python.typecast_tts.monotonic_ns",
            side_effect=lambda: int(
                (now - datetime(2026, 1, 1)).total_seconds() * 1_000_000_000
            ),
        ):
            clock.now.side_effect = lambda: now
            try:
                for request_id in ("first", "recovery"):
                    events.clear()
                    metrics.clear()
                    # Enter the inherited HTTP handler at its queue dispatch boundary.
                    extension.request_states[request_id] = (
                        RequestState.FINALIZING
                    )
                    extension._processing_request_id = request_id
                    await extension.request_tts(
                        TTSTextInput(
                            request_id=request_id,
                            text=request_id,
                            text_input_end=True,
                        )
                    )
                    mode = scenario if request_id == "first" else "success"
                    names = [name for name, _ in events]
                    expected = {
                        "success": [
                            "tts_audio_start",
                            "pcm",
                            "pcm",
                            "tts_audio_end",
                        ],
                        "error": [
                            "tts_audio_start",
                            "pcm",
                            "error",
                            "tts_audio_end",
                        ],
                        "flush": ["tts_audio_start", "pcm", "tts_audio_end"],
                        "empty": ["tts_audio_end"],
                    }
                    assert names == expected[mode]
                    end = events[-1][1]
                    assert end["request_id"] == request_id
                    assert (
                        end["request_total_audio_duration_ms"]
                        == {
                            "success": 150,
                            "error": 100,
                            "flush": 100,
                            "empty": 0,
                        }[mode]
                    )
                    assert end["request_event_interval_ms"] == (
                        0 if mode == "empty" else 275
                    )
                    assert (
                        end["reason"]
                        == {
                            "success": TTSAudioEndReason.REQUEST_END,
                            "error": TTSAudioEndReason.ERROR,
                            "flush": TTSAudioEndReason.INTERRUPTED,
                            "empty": TTSAudioEndReason.REQUEST_END,
                        }[mode].value
                    )
                    if mode != "empty":
                        assert events[0][1]["request_id"] == request_id
                    pcm = b"".join(
                        body for name, body in events if name == "pcm"
                    )
                    assert pcm == (
                        b""
                        if mode == "empty"
                        else b"\x01\x02" * 3200
                        + (b"\x03\x04" * 1600 if mode == "success" else b"")
                    )
                    assert (
                        extension.request_states[request_id]
                        == RequestState.COMPLETED
                    )
                    assert extension._processing_request_id is None
                    assert extension.current_audio_request_id is None
                    assert [m["ttfb"] for m in metrics if "ttfb" in m] == (
                        [] if mode == "empty" else [pytest.approx(100, abs=1)]
                    )
                    usage = [m for m in metrics if "output_characters" in m]
                    assert len(usage) == 1
                    assert usage[0]["output_characters"] == len(request_id)
                    assert usage[0]["input_characters"] == 0
                    assert usage[0]["recv_audio_duration"] == len(pcm) / 64
                    assert extension.output_characters == 0
                    assert extension.recv_audio_chunks_len == 0
                    assert request_id not in extension.recorder_map
                    dump = tmp_path / f"typecast_dump_{request_id}.pcm"
                    if pcm:
                        assert dump.read_bytes() == pcm
                    else:
                        assert not dump.exists() or dump.read_bytes() == b""
            finally:
                await extension.client.clean()
        sdk.__aexit__.assert_awaited_once_with(None, None, None)

    asyncio.run(run())


def test_streaming_wav_to_pcm16_strips_header_across_chunks():
    converter = StreamingWavToPcm16()
    header = WAV_HEADER

    assert converter.feed(header[:20]) == b""
    assert converter.feed(header[20:] + b"\x01\x02\x03") == b"\x01\x02"
    assert converter.feed(b"\x04\x05") == b"\x03\x04"
    assert converter.feed(b"\x06") == b"\x05\x06"


def test_streaming_wav_to_pcm16_strips_header_in_single_chunk():
    converter = StreamingWavToPcm16()
    header = WAV_HEADER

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


def test_client_preserves_sdk_headers_and_adds_ten_user_agent():
    async def run():
        headers = []

        async def stream(request):
            headers.append(dict(request.headers))
            return web.Response(
                body=WAV_HEADER + b"\x01\x02", content_type="audio/wav"
            )

        app = web.Application()
        app.router.add_post("/v1/text-to-speech/stream", stream)
        async with TestServer(app) as server:
            config = TypecastTTSConfig(
                params={
                    "api_key": "test_api_key",
                    "voice_id": "test_voice_id",
                    "url": str(server.make_url("/")),
                }
            )
            config.update_params()
            client = TypecastTTSClient(config, MagicMock())
            try:
                for _ in range(2):
                    events = [
                        event async for event in client.get("hello", "id")
                    ]
                    assert events == [
                        (b"\x01\x02", TTS2HttpResponseEventType.RESPONSE),
                        (None, TTS2HttpResponseEventType.END),
                    ]
                session = client._client.session
            finally:
                await client.clean()
            assert session.closed

        assert len(headers) == 2
        for request_headers in headers:
            user_agent = request_headers["User-Agent"]
            assert user_agent.startswith("typecast-python/0.3.15 ")
            assert " Python/" in user_agent
            assert "mode=async; base=custom; transport=rest" in user_agent
            assert user_agent.endswith(" ten-framework")
            assert user_agent.count("ten-framework") == 1
            assert request_headers["X-API-KEY"] == "test_api_key"

    asyncio.run(run())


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


@pytest.mark.parametrize(
    "mode",
    [
        "first_byte",
        "next_byte",
        "401",
        "429",
        "500",
        "octet",
        "html",
        "json",
        "truncated",
        "odd",
    ],
)
def test_real_http_response_cleanup_and_recovery(mode):
    async def run():
        waiting, release, server_done, got_audio, completed = (
            asyncio.Event() for _ in range(5)
        )
        events = []
        transports = []
        pcm = b"\x01\x02" * 3200
        # Standard PCM16 mono WAV header; the body can be served as octet-stream.

        header = (
            b"RIFF"
            + struct.pack("<I", 36 + len(pcm))
            + b"WAVEfmt "
            + struct.pack("<IHHIIHH", 16, 1, 1, 32000, 64000, 2, 16)
            + b"data"
            + struct.pack("<I", len(pcm))
        )

        async def serve(request):
            body = await request.json()
            if body["text"] == "recovery" or mode == "octet":
                return web.Response(
                    body=header + pcm, content_type="application/octet-stream"
                )
            if mode.isdigit():
                return web.Response(
                    status=int(mode),
                    text="upstream unavailable",
                    content_type="text/html",
                )
            if mode in ("html", "json", "truncated", "odd"):
                body, content_type = {
                    "html": (b"<html>upstream error</html>" * 4, "text/html"),
                    "json": (b'{"error":"unavailable"}', "application/json"),
                    "truncated": (header[:20], "audio/wav"),
                    "odd": (header + pcm + b"\x01", "audio/wav"),
                }[mode]
                return web.Response(body=body, content_type=content_type)
            transport = request.transport
            transports.append(transport)
            response = web.StreamResponse(headers={"Content-Type": "audio/wav"})
            await response.prepare(request)
            if mode == "next_byte":
                await response.write(header + pcm)
            waiting.set()
            try:
                await release.wait()
                await response.write(
                    header + pcm if mode == "first_byte" else pcm
                )
            except ConnectionResetError:
                pass
            finally:
                server_done.set()
            return response

        env = MagicMock()

        async def send_data(data):
            body, _ = data.get_property_to_json()
            if data.get_name() != "metrics":
                events.append((data.get_name(), json.loads(body)))

        async def send_audio(frame):
            buffer = frame.lock_buf()
            try:
                events.append(("pcm", bytes(buffer)))
            finally:
                frame.unlock_buf(buffer)
            got_audio.set()

        env.send_data = AsyncMock(side_effect=send_data)
        env.send_audio_frame = AsyncMock(side_effect=send_audio)
        app = web.Application()
        app.router.add_post("/v1/text-to-speech/stream", serve)
        async with TestServer(app) as server:
            extension = TypecastTTSExtension("test")
            extension.ten_env = env
            extension.config = TypecastTTSConfig(
                params={
                    "api_key": "local-test-key",
                    "voice_id": "voice",
                    "url": str(server.make_url("/")),
                }
            )
            extension.config.update_params()
            extension.config.validate()
            extension.client = TypecastTTSClient(extension.config, env)
            original_finish = extension.finish_request

            async def finish(*args, **kwargs):
                await original_finish(*args, **kwargs)
                completed.set()

            extension.finish_request = finish

            async def input_data(name, payload):
                data = Data.create(name)
                data.set_property_from_json(None, json.dumps(payload))
                await extension.on_data(env, data)

            async def released_response():
                while extension.client._client.session.connector._acquired or (
                    transports and not transports[0].is_closing()
                ):
                    await asyncio.sleep(0.005)

            loop = asyncio.create_task(extension._process_input_queue(env))
            try:
                await input_data(
                    "tts_text_input",
                    {
                        "request_id": "first",
                        "text": "first",
                        "text_input_end": True,
                    },
                )
                if mode in ("first_byte", "next_byte"):
                    await asyncio.wait_for(waiting.wait(), 2)
                    if mode == "next_byte":
                        await asyncio.wait_for(got_audio.wait(), 2)
                    await asyncio.wait_for(
                        input_data("tts_flush", {"flush_id": "f"}), 2
                    )
                    await asyncio.wait_for(released_response(), 2)
                    assert [name for name, _ in events] == (
                        [
                            "tts_audio_start",
                            "pcm",
                            "tts_audio_end",
                            "tts_flush_end",
                        ]
                        if mode == "next_byte"
                        else ["tts_flush_end"]
                    )
                    if mode == "next_byte":
                        assert (
                            events[2][1]["reason"]
                            == TTSAudioEndReason.INTERRUPTED.value
                        )
                        assert (
                            events[2][1]["request_total_audio_duration_ms"]
                            == 100
                        )
                else:
                    await asyncio.wait_for(completed.wait(), 2)
                    assert [name for name, _ in events] == (
                        ["tts_audio_start", "pcm", "tts_audio_end"]
                        if mode == "octet"
                        else (
                            ["tts_audio_start", "pcm", "error", "tts_audio_end"]
                            if mode == "odd"
                            else ["error", "tts_audio_end"]
                        )
                    )
                    assert (
                        events[-1][1]["reason"]
                        == (
                            TTSAudioEndReason.REQUEST_END
                            if mode == "octet"
                            else TTSAudioEndReason.ERROR
                        ).value
                    )
                events.clear()
                completed.clear()
                await input_data(
                    "tts_text_input",
                    {
                        "request_id": "recovery",
                        "text": "recovery",
                        "text_input_end": True,
                    },
                )
                await asyncio.wait_for(completed.wait(), 2)
                assert [name for name, _ in events] == [
                    "tts_audio_start",
                    "pcm",
                    "tts_audio_end",
                ]
                assert events[0][1]["request_id"] == "recovery"
                assert events[1][1] == pcm
                assert events[2][1]["request_id"] == "recovery"
                assert events[2][1]["request_total_audio_duration_ms"] == 100
                assert not extension.client._client.session.connector._acquired
                release.set()
                if transports:
                    await asyncio.wait_for(server_done.wait(), 2)
                    assert (
                        len(events) == 3
                    )  # The stalled response cannot emit late PCM.
                assert extension._processing_request_id is None
            finally:
                release.set()
                await extension.input_queue.put(None)
                loop.cancel()
                await asyncio.gather(loop, return_exceptions=True)
                session = extension.client._client.session
                await extension.client.clean()
                assert session.closed

    asyncio.run(run())


def test_dump_stat_failure_finishes_and_recovers(tmp_path):
    async def run():
        env = MagicMock()
        events = []

        async def send_data(data):
            body, _ = data.get_property_to_json()
            if data.get_name() != "metrics":
                events.append((data.get_name(), json.loads(body)))

        env.send_data = AsyncMock(side_effect=send_data)
        env.send_audio_frame = AsyncMock()
        extension = TypecastTTSExtension("test")
        extension.ten_env = env
        extension.config = TypecastTTSConfig(
            dump=True,
            dump_path=str(tmp_path),
            params={"api_key": "key", "voice_id": "voice"},
        )
        extension.client = MagicMock()
        extension.client.close_stream = AsyncMock()
        extension.client.get_extra_metadata.return_value = {}

        async def stream(*_):
            yield b"\x01\x02" * 3200, TTS2HttpResponseEventType.RESPONSE
            yield None, TTS2HttpResponseEventType.END

        extension.client.get = stream
        with patch(
            "typecast_tts_python.extension.os.path.getsize",
            side_effect=[PermissionError("cannot stat dump"), 0],
        ):
            for request_id, reason in (
                ("first", TTSAudioEndReason.ERROR),
                ("recovery", TTSAudioEndReason.REQUEST_END),
            ):
                events.clear()
                extension.request_states[request_id] = RequestState.FINALIZING
                extension._processing_request_id = request_id
                await extension.request_tts(
                    TTSTextInput(
                        request_id=request_id, text="text", text_input_end=True
                    )
                )
                assert events[-1][0] == "tts_audio_end"
                assert events[-1][1]["reason"] == reason.value
                assert events[-1][1]["request_total_audio_duration_ms"] == (
                    0 if request_id == "first" else 100
                )
                assert (
                    extension.request_states[request_id]
                    == RequestState.COMPLETED
                )
                assert extension._processing_request_id is None

    asyncio.run(run())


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
    wav_header = WAV_HEADER
    audio_chunk_1 = b"\x01\x02\x03\x04"
    audio_chunk_2 = b"\x05\x06\x07\x08"

    async def mock_text_to_speech_stream(request, chunk_size):
        assert request.text == "hello typecast"
        assert request.output.audio_format == "wav"
        assert request.output.remove_silence_ms == 0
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
                "output": {"remove_silence_ms": 0},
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


# The wall-clock time a request's audio starts at, as the tests pin it.
CLOCK_BASE_MS = 1_800_000_000_000


def run_words_tester(tester, mock_client, enable_words=True, clock=None):
    property_json = {**TYPECAST_PROPERTY, "enable_words": enable_words}
    with patch(
        "typecast_tts_python.typecast_tts.AsyncTypecast",
        return_value=mock_client,
    ), patch(
        "typecast_tts_python.extension._wall_clock_ms",
        side_effect=clock or (lambda: CLOCK_BASE_MS),
    ):
        tester.set_test_mode_single(
            "typecast_tts_python", json.dumps(property_json)
        )
        err = tester.run()
    assert err is None, err.error_message() if err else ""
    assert tester.audio_end_received


def words_of(result):
    """Words with times relative to the request's audio start."""
    return [
        (w["word"], w["start_ms"] - CLOCK_BASE_MS, w["duration_ms"])
        for w in result["words"]
    ]


def relative(times):
    return [t - CLOCK_BASE_MS for t in times]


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
    assert result["start_ms"] == CLOCK_BASE_MS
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
    assert (
        tester.text_results[1]["words"][1]["start_ms"] == CLOCK_BASE_MS + 1000
    )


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
    assert second["start_ms"] == CLOCK_BASE_MS + 400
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
    assert relative(tester.frame_timestamps) == [0, 128, 256, 384, 500, 628]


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
    assert relative(tester.frame_timestamps) == [0, 128, 0, 128]
    assert relative(
        [r["words"][0]["start_ms"] for r in tester.text_results]
    ) == [0, 0]


def test_enable_words_times_are_wall_clock_per_request():
    # Consumers order history by these times, so they must be wall-clock times
    # (as other TTS extensions send), not offsets from the request's start.
    pcm = b"\x01\x00" * 8192
    mock_client = make_mock_sdk(
        [
            make_timestamps_response(pcm, [("one.", 0.08, 0.1)]),
            make_timestamps_response(pcm, [("two.", 0.0, 0.1)]),
        ]
    )
    tester = TypecastTwoRequestsTester(
        [("tts_request_1", "one."), ("tts_request_2", "two.")]
    )
    starts = iter([CLOCK_BASE_MS, CLOCK_BASE_MS + 5000])

    run_words_tester(tester, mock_client, clock=lambda: next(starts))

    first, second = tester.text_results
    assert first["start_ms"] == CLOCK_BASE_MS + 80
    assert first["words"][0]["start_ms"] == CLOCK_BASE_MS + 80
    assert second["start_ms"] == CLOCK_BASE_MS + 5000
    # Frames share the words' clock: one base per request.
    assert tester.frame_timestamps == [
        CLOCK_BASE_MS,
        CLOCK_BASE_MS + 128,
        CLOCK_BASE_MS + 5000,
        CLOCK_BASE_MS + 5128,
    ]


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

    starts = relative(
        [result["words"][-1]["start_ms"] for result in tester.text_results]
    )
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
            yield WAV_HEADER + pcm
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
    config.params["output"]["remove_silence_ms"] = 0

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
    assert request.output.remove_silence_ms == 0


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


def test_ttfb_measures_from_adapter_call_to_first_audio():
    client = TypecastTTSClient(TypecastTTSConfig(params={}), MagicMock())

    async def events(text, request_id):
        yield None, TTS2HttpResponseEventType.END
        yield b"audio", TTS2HttpResponseEventType.RESPONSE
        yield b"more", TTS2HttpResponseEventType.RESPONSE

    async def run():
        with patch.object(client, "_get", side_effect=events), patch(
            "typecast_tts_python.typecast_tts.monotonic_ns",
            side_effect=[1_000_000_000, 1_125_000_000],
        ):
            stream = client.get("hello", "request")
            assert client.ttfb_ms is None
            assert len([item async for item in stream]) == 3
            assert client.ttfb_ms == 125

    asyncio.run(run())
