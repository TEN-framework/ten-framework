# pylint: disable=protected-access,unused-argument
import asyncio
import json
from unittest.mock import AsyncMock, MagicMock

import pytest
import websockets
from ten_ai_base.utils import redact_json

from yoob_asr_python.config import YoobASRConfig
from yoob_asr_python.extension import (
    YoobASRExtension,
    _ConnectionCallbacks,
    _is_fatal,
)
from yoob_asr_python.reconnect_manager import ReconnectManager
from yoob_asr_python.recognition import (
    YoobASRError,
    YoobASRRecognition,
    YoobASRRecognitionCallback,
)

FATAL = -1000
NON_FATAL = 1000


class FakeTimeline:
    def __init__(self):
        self.user_ms = 0

    def get_audio_duration_before_time(self, value: int) -> int:
        return value

    def add_user_audio(self, ms: int) -> None:
        self.user_ms += ms

    def get_total_user_audio_duration(self) -> int:
        return self.user_ms

    def reset(self) -> None:
        self.user_ms = 0


def _config(**params) -> YoobASRConfig:
    config = YoobASRConfig(params={"api_key": "yoob-test-key", **params})
    config.apply_defaults()
    return config


def _extension(config: YoobASRConfig | None = None) -> YoobASRExtension:
    extension = YoobASRExtension("yoob_asr_python")
    extension.ten_env = MagicMock()
    extension.audio_timeline = FakeTimeline()
    extension.config = config or _config()
    extension.reconnect_manager = ReconnectManager(
        base_delay=0.0, max_attempts=extension.config.reconnect_max_attempts
    )
    extension.metadata = {"session_id": "session-123", "turn_id": 9}
    extension.session_id = "session-123"
    extension.send_asr_result = AsyncMock()
    extension.send_asr_error = AsyncMock()
    extension.send_asr_finalize_end = AsyncMock()
    extension.send_connect_delay_metrics = AsyncMock()
    extension.on_connected = AsyncMock()
    extension.on_disconnected = AsyncMock()
    extension._emit_connection_transition = AsyncMock()
    return extension


def _connected_recognition(utterance_open=False, final=True):
    recognition = MagicMock()
    recognition.is_connected.return_value = True
    recognition.utterance_open = utterance_open
    recognition.end_utterance = AsyncMock()
    recognition.wait_for_final = AsyncMock(return_value=final)
    recognition.send_audio_frame = AsyncMock()
    recognition.close = AsyncMock()
    return recognition


# ---- config ----


def test_config_defaults_and_validation():
    config = _config()
    config.validate_config()
    assert config.params["model"] == "yoob-asr-turbo-v1"
    assert config.params["sample_rate"] == 16000
    assert config.reconnect_max_attempts == 0
    assert config.normalized_language == "en-US"
    assert config.api_language == "en"

    with pytest.raises(ValueError):
        _config(sample_rate=8000).validate_config()
    with pytest.raises(ValueError):
        _config(model="other").validate_config()
    with pytest.raises(ValueError):
        YoobASRConfig(params={}).validate_config()
    bad = _config()
    bad.reconnect_max_attempts = -1
    with pytest.raises(ValueError):
        bad.validate_config()


def test_language_codes():
    assert _config(language="de-DE").api_language == "de"
    assert _config(language="de-DE").normalized_language == "de-DE"
    assert _config(language="zh").normalized_language == "zh-CN"
    assert _config(language="es").normalized_language == "es-ES"


def test_config_redacts_key():
    dumped = _config(api_key="yoob_secret_value").to_json(
        sensitive_handling=True
    )
    assert "yoob_secret_value" not in dumped


def test_vendor_metadata_and_redaction():
    extension = YoobASRExtension("yoob_asr_python")
    assert extension.vendor_metadata() == {}
    extension.config = _config(api_key="yoob_secret_value", language="de-DE")
    metadata = extension.vendor_metadata()
    assert metadata["model"] == "yoob-asr-turbo-v1"
    assert metadata["language"] == "de"
    assert metadata["url"].startswith("wss://tts-api.yoob.com/")
    assert "yoob_secret_value" not in json.dumps(redact_json(metadata))


def test_url_carries_model_language_and_vocabulary():
    recognition = YoobASRRecognition(
        api_key="k",
        audio_timeline=FakeTimeline(),
        ten_env=MagicMock(),
        config=_config(
            model="yoob-asr-pro-v1", vocabulary=["Yoob", "TEN"]
        ).params,
        language="de",
        callback=MagicMock(),
    )
    url = recognition.build_url()
    assert url.startswith(
        "wss://tts-api.yoob.com/v1/audio/transcriptions/stream?"
    )
    assert "model=yoob-asr-pro-v1" in url
    assert "language=de" in url
    assert "vocabulary=Yoob%2CTEN" in url


def test_fatal_codes():
    assert _is_fatal("invalid_api_key")
    assert _is_fatal("unsupported_language")
    assert _is_fatal("401")
    assert not _is_fatal("busy")
    assert not _is_fatal("rate_limit_exceeded")
    assert not _is_fatal("connection_closed")
    assert not _is_fatal(None)


# ---- results ----


def test_final_result_shape_and_words():
    async def _run():
        extension = _extension()
        await extension.on_final(
            {
                "type": "final",
                "utt": 1,
                "start": 0.24,
                "end": 1.28,
                "text": "Give any AI",
                "words": [
                    ["Give", 0.24, 0.56],
                    ["any", 0.64, 0.8],
                    ["AI", 0.88, 1.28],
                ],
            }
        )
        result = extension.send_asr_result.await_args.args[0]
        assert result.text == "Give any AI"
        assert result.final is True
        assert result.start_ms == 240
        assert result.duration_ms == 1040
        assert result.language == "en-US"
        assert result.metadata["session_id"] == "session-123"
        assert result.metadata["asr_info"]["vendor"] == "yoob"
        assert result.metadata["asr_info"]["utterance"] == 1
        assert [w.word for w in result.words] == ["Give", "any", "AI"]
        assert result.words[1].start_ms == 640
        assert result.words[1].duration_ms == 160
        assert all(w.stable for w in result.words)
        # The input metadata is never mutated.
        assert extension.metadata == {"session_id": "session-123", "turn_id": 9}

    asyncio.run(_run())


def test_emitted_result_json():
    async def _run():
        extension = _extension()
        del extension.send_asr_result  # the real base-class sender
        sent = []

        async def send_data(data):
            sent.append(data)

        extension.ten_env.send_data = send_data
        await extension.on_final({"text": "hello", "start": 0.0, "end": 0.5})
        results = [d for d in sent if d.get_name() == "asr_result"]
        assert len(results) == 1
        payload = json.loads(results[0].get_property_to_json("")[0])
        assert payload["text"] == "hello"
        assert payload["final"] is True
        assert payload["language"] == "en-US"
        assert payload["metadata"]["session_id"] == "session-123"
        assert payload["metadata"]["asr_info"]["vendor"] == "yoob"
        assert "session_id" not in {k for k in payload if k != "metadata"}

    asyncio.run(_run())


def test_partials_follow_interim_results_and_empty_text_is_dropped():
    async def _run():
        extension = _extension()
        await extension.on_partial({"text": "Give", "start": 0.0, "end": 0.3})
        result = extension.send_asr_result.await_args.args[0]
        assert result.final is False

        extension = _extension(_config(interim_results=False))
        await extension.on_partial({"text": "Give", "start": 0.0, "end": 0.3})
        extension.send_asr_result.assert_not_awaited()

        extension = _extension()
        await extension.on_final({"text": "  ", "start": 0.0, "end": 0.3})
        extension.send_asr_result.assert_not_awaited()

    asyncio.run(_run())


def test_timestamps_never_negative_and_offset_after_reconnect():
    async def _run():
        extension = _extension()
        extension.sent_user_audio_duration_ms_before_last_reset = 5000
        await extension.on_final({"text": "hi", "start": 1.0, "end": 1.5})
        result = extension.send_asr_result.await_args.args[0]
        assert result.start_ms == 6000

        await extension.on_final({"text": "hi", "start": 1.0, "end": 0.5})
        result = extension.send_asr_result.await_args.args[0]
        assert result.duration_ms == 0

    asyncio.run(_run())


# ---- finalize ----


def test_finalize_without_speech_ends_at_once():
    async def _run():
        extension = _extension()
        extension.recognition = _connected_recognition(utterance_open=False)
        extension.finalize_id = "f1"
        await extension.finalize("session-123")
        extension.recognition.end_utterance.assert_awaited_once()
        extension.recognition.wait_for_final.assert_not_awaited()
        extension.send_asr_finalize_end.assert_awaited_once()
        assert extension.finalize_id == "f1"

    asyncio.run(_run())


def test_finalize_with_speech_waits_for_final_even_on_timeout():
    async def _run():
        extension = _extension()
        extension.recognition = _connected_recognition(
            utterance_open=True, final=False
        )
        await extension.finalize("session-123")
        extension.recognition.wait_for_final.assert_awaited_once_with(2000)
        extension.send_asr_finalize_end.assert_awaited_once()

    asyncio.run(_run())


def test_finalize_send_failure_still_ends():
    async def _run():
        extension = _extension()
        extension.recognition = _connected_recognition(utterance_open=True)
        extension.recognition.end_utterance.side_effect = RuntimeError("boom")
        await extension.finalize("session-123")
        extension.send_asr_finalize_end.assert_awaited_once()

    asyncio.run(_run())


def test_concurrent_finalizes_keep_their_own_ids():
    async def _run():
        extension = _extension()
        recognition = _connected_recognition(utterance_open=True)
        release = asyncio.Event()

        async def slow_final(_timeout_ms):
            await release.wait()
            return True

        recognition.wait_for_final.side_effect = slow_final
        extension.recognition = recognition
        echoed = []

        async def finalize_end():
            echoed.append(extension.finalize_id)

        extension.send_asr_finalize_end = finalize_end
        extension.finalize_id = "first"
        first = asyncio.create_task(extension.finalize("session-123"))
        await asyncio.sleep(0)
        extension.finalize_id = "second"
        second = asyncio.create_task(extension.finalize("session-123"))
        await asyncio.sleep(0.01)
        release.set()
        await asyncio.gather(first, second)
        assert echoed == ["first", "second"]

    asyncio.run(_run())


def test_finalize_while_disconnected_ends_after_reconnect():
    async def _run():
        extension = _extension()
        extension.recognition = None
        await extension.finalize("session-123")
        extension.send_asr_finalize_end.assert_awaited_once()
        assert extension._end_after_reconnect

        extension.recognition = _connected_recognition()
        extension._flush_buffered_audio_frames = AsyncMock()
        await extension.on_open()
        extension.on_connected.assert_awaited_once()
        extension._flush_buffered_audio_frames.assert_awaited_once()
        extension.recognition.end_utterance.assert_awaited_once()
        assert not extension._end_after_reconnect

    asyncio.run(_run())


# ---- audio ----


def test_send_audio_returns_false_while_disconnected_or_swapping():
    async def _run():
        frame = MagicMock()
        frame.lock_buf.return_value = bytearray(b"\x01\x00" * 160)
        extension = _extension()
        extension.recognition = None
        assert await extension.send_audio(frame, "session-123") is False
        frame.unlock_buf.assert_called_once()

        extension.recognition = _connected_recognition()
        extension._swapping = True
        assert await extension.send_audio(frame, "session-123") is False

        extension._swapping = False
        assert await extension.send_audio(frame, "session-123") is True
        extension.recognition.send_audio_frame.assert_awaited_once()

        extension.recognition.send_audio_frame.side_effect = RuntimeError("x")
        assert await extension.send_audio(frame, "session-123") is False

    asyncio.run(_run())


# ---- connection, errors and reconnect ----


def test_start_connection_fatal_handshake_error_does_not_retry():
    async def _run():
        extension = _extension()
        extension._connect_recognition = AsyncMock(
            side_effect=YoobASRError("bad key", code="invalid_api_key")
        )
        extension._schedule_reconnect = MagicMock()
        await extension.start_connection()
        error, vendor = extension.send_asr_error.await_args.args
        assert error.code == FATAL
        assert vendor.code == "invalid_api_key"
        extension.on_disconnected.assert_awaited_once()
        extension._schedule_reconnect.assert_not_called()
        assert extension._fatal_error

        # Later attempts make no connection.
        extension._connect_recognition.reset_mock()
        await extension.start_connection()
        extension._connect_recognition.assert_not_awaited()

    asyncio.run(_run())


def test_invalid_config_makes_no_connection_attempt():
    async def _run():
        extension = _extension()
        extension._init_failed = True
        extension._connect_recognition = AsyncMock()
        await extension.start_connection()
        extension._connect_recognition.assert_not_awaited()
        extension.send_asr_error.assert_not_awaited()

    asyncio.run(_run())


def test_transient_failure_schedules_one_reconnect():
    async def _run():
        extension = _extension()
        extension._connect_recognition = AsyncMock(
            side_effect=YoobASRError("busy", code="busy")
        )
        extension._schedule_reconnect = MagicMock()
        await extension.start_connection()
        assert extension.send_asr_error.await_args.args[0].code == NON_FATAL
        extension._schedule_reconnect.assert_called_once()

        # A retry propagates the failure to the retry budget instead.
        extension._schedule_reconnect.reset_mock()
        with pytest.raises(YoobASRError):
            await extension.start_connection(_propagate_error=True)
        extension._schedule_reconnect.assert_not_called()

    asyncio.run(_run())


def test_unlimited_retries_keep_going_without_fatal():
    async def _run():
        extension = _extension()
        attempts = []

        async def connect():
            attempts.append(1)
            if len(attempts) < 12:
                raise YoobASRError("busy", code="busy")

        extension._connect_recognition = connect
        await extension._reconnect_loop()
        assert len(attempts) == 12
        codes = [
            c.args[0].code for c in extension.send_asr_error.await_args_list
        ]
        assert codes == [NON_FATAL] * 11
        assert not extension._fatal_error

    asyncio.run(_run())


def test_bounded_retries_end_with_one_fatal():
    async def _run():
        config = _config()
        config.reconnect_max_attempts = 2
        extension = _extension(config)
        extension._connect_recognition = AsyncMock(
            side_effect=YoobASRError("busy", code="busy")
        )
        await extension._reconnect_loop()
        assert extension._connect_recognition.await_count == 2
        codes = [
            c.args[0].code for c in extension.send_asr_error.await_args_list
        ]
        assert codes == [NON_FATAL, NON_FATAL, FATAL]
        assert extension._fatal_error

    asyncio.run(_run())


def test_successful_handshake_resets_retry_counter():
    async def _run():
        extension = _extension()
        extension.reconnect_manager.attempts = 5
        extension.recognition = _connected_recognition()
        extension._flush_buffered_audio_frames = AsyncMock()
        await extension.on_open()
        assert extension.reconnect_manager.attempts == 0

    asyncio.run(_run())


def test_vendor_errors_separate_severity_and_vendor_info():
    async def _run():
        extension = _extension()
        await extension.on_error("bad key", "invalid_api_key")
        error, vendor = extension.send_asr_error.await_args.args
        assert error.code == FATAL
        assert (vendor.vendor, vendor.code) == ("yoob", "invalid_api_key")
        assert extension._fatal_error

        extension = _extension()
        await extension.on_error("too many streams", "busy")
        error, vendor = extension.send_asr_error.await_args.args
        assert error.code == NON_FATAL
        assert vendor.code == "busy"
        assert not extension._fatal_error

    asyncio.run(_run())


def test_close_reports_disconnected_and_schedules_reconnect():
    async def _run():
        extension = _extension()
        extension._reconnect_loop = AsyncMock()
        await extension.on_close()
        extension.on_disconnected.assert_awaited_once()
        await asyncio.sleep(0)
        extension._reconnect_loop.assert_awaited_once()

        # Error then close: still one reconnect chain.
        extension._reconnect_task = asyncio.create_task(asyncio.sleep(1))
        extension._reconnect_loop.reset_mock()
        await extension.on_close()
        await asyncio.sleep(0)
        extension._reconnect_loop.assert_not_awaited()
        extension._reconnect_task.cancel()

    asyncio.run(_run())


def test_no_reconnect_after_fatal_or_stop():
    async def _run():
        for latch in ("_fatal_error", "_stop_requested", "stopped"):
            extension = _extension()
            setattr(extension, latch, True)
            extension._reconnect_loop = AsyncMock()
            await extension.on_close()
            await asyncio.sleep(0)
            extension._reconnect_loop.assert_not_awaited()

    asyncio.run(_run())


def test_stop_cancels_reconnect_and_ignores_late_callbacks():
    async def _run():
        extension = _extension()
        recognition = _connected_recognition()
        extension.recognition = recognition
        callbacks = _ConnectionCallbacks(extension, extension.connection_epoch)
        sleeper = asyncio.create_task(asyncio.sleep(10))
        extension._reconnect_task = sleeper

        await extension.stop_connection()
        await extension.stop_connection()  # idempotent

        assert sleeper.cancelled()
        recognition.close.assert_awaited_once()
        assert extension.recognition is None
        extension._reconnect_loop = AsyncMock()
        await callbacks.on_close()
        await callbacks.on_final({"text": "late", "start": 0, "end": 1})
        extension.on_disconnected.assert_not_awaited()
        extension.send_asr_result.assert_not_awaited()

    asyncio.run(_run())


def test_replacement_retires_the_old_connection():
    async def _run():
        extension = _extension()
        old = _connected_recognition()
        extension.recognition = old
        old_callbacks = _ConnectionCallbacks(
            extension, extension.connection_epoch
        )
        started = []

        async def fake_start(self, timeout=10):
            started.append(self)

        original = YoobASRRecognition.start
        YoobASRRecognition.start = fake_start
        try:
            await extension._connect_recognition()
        finally:
            YoobASRRecognition.start = original
        old.close.assert_awaited_once()
        assert extension.recognition is started[0]
        # The old connection's close no longer touches the new one.
        await old_callbacks.on_close()
        assert extension.recognition is started[0]
        extension.on_disconnected.assert_not_awaited()

    asyncio.run(_run())


# ---- the socket client against a local stand-in for the Yoob API ----


class Recorder(YoobASRRecognitionCallback):
    def __init__(self):
        self.opened = 0
        self.partials: list[dict] = []
        self.finals: list[dict] = []
        self.errors: list[tuple] = []
        self.closed = asyncio.Event()

    async def on_open(self):
        self.opened += 1

    async def on_partial(self, message_data):
        self.partials.append(message_data)

    async def on_final(self, message_data):
        self.finals.append(message_data)

    async def on_error(self, error_msg, error_code=None):
        self.errors.append((error_msg, error_code))

    async def on_close(self):
        self.closed.set()


async def _fake_yoob(ws):
    auth = ws.request.headers.get("Authorization")
    if auth != "Bearer good":
        await ws.send(
            json.dumps(
                {
                    "type": "error",
                    "code": "invalid_api_key",
                    "message": "Missing or incorrect API key",
                }
            )
        )
        await ws.close(1008)
        return
    await ws.send(
        json.dumps({"type": "ready", "id": "abc", "sample_rate": 16000})
    )
    received = 0
    async for message in ws:
        if isinstance(message, bytes):
            received += len(message)
            if received >= 3200:
                await ws.send(json.dumps({"type": "vad", "speech": True}))
                await ws.send(
                    json.dumps(
                        {
                            "type": "partial",
                            "utt": 1,
                            "start": 0.0,
                            "end": 0.1,
                            "text": "hello",
                        }
                    )
                )
            continue
        kind = json.loads(message).get("type")
        if kind == "end":
            await ws.send(
                json.dumps(
                    {
                        "type": "final",
                        "utt": 1,
                        "start": 0.0,
                        "end": 0.2,
                        "text": "hello world",
                        "words": [["hello", 0.0, 0.1], ["world", 0.1, 0.2]],
                        "reason": "end",
                    }
                )
            )
        elif kind == "drop":
            ws.transport.abort()  # no close handshake
            return
        elif kind == "bye":
            await ws.close(1000)
            return


def _recognition(port, key, recorder, timeline=None):
    params = _config(base_url=f"ws://127.0.0.1:{port}").params
    return YoobASRRecognition(
        key, timeline or FakeTimeline(), MagicMock(), params, "en", recorder
    )


def test_recognition_against_local_socket():
    async def _run():
        async with websockets.serve(_fake_yoob, "127.0.0.1", 0) as server:
            port = server.sockets[0].getsockname()[1]
            recorder = Recorder()
            timeline = FakeTimeline()
            recognition = _recognition(port, "good", recorder, timeline)
            await recognition.start(timeout=5)
            assert recorder.opened == 1
            assert recognition.session_id == "abc"
            assert recognition.is_connected()
            await recognition.send_audio_frame(b"\x00\x00" * 1600)
            assert timeline.user_ms == 100
            assert not recognition.audible_since_final
            loud = (2000).to_bytes(2, "little", signed=True) * 160
            await recognition.send_audio_frame(loud)
            assert recognition.utterance_open
            for _ in range(50):
                if recognition.speech_reported:
                    break
                await asyncio.sleep(0.02)
            assert recognition.speech_reported
            await recognition.end_utterance()
            assert await recognition.wait_for_final(2000)
            assert recorder.partials[0]["text"] == "hello"
            assert recorder.finals[0]["text"] == "hello world"
            assert not recognition.utterance_open
            await recognition.close()
            assert not recognition.is_connected()

            bad = _recognition(port, "wrong", Recorder())
            with pytest.raises(YoobASRError) as err:
                await bad.start(timeout=5)
            assert err.value.code == "invalid_api_key"
            assert not bad.is_connected()

    asyncio.run(_run())


def test_clean_close_is_not_an_error_but_a_drop_is():
    async def _run():
        async with websockets.serve(_fake_yoob, "127.0.0.1", 0) as server:
            port = server.sockets[0].getsockname()[1]

            recorder = Recorder()
            recognition = _recognition(port, "good", recorder)
            await recognition.start(timeout=5)
            await recognition.websocket.send(json.dumps({"type": "bye"}))
            await asyncio.wait_for(recorder.closed.wait(), 5)
            assert recorder.errors == []

            recorder = Recorder()
            recognition = _recognition(port, "good", recorder)
            await recognition.start(timeout=5)
            await recognition.websocket.send(json.dumps({"type": "drop"}))
            await asyncio.wait_for(recorder.closed.wait(), 5)
            assert [code for _, code in recorder.errors] == [
                "connection_closed"
            ]

    asyncio.run(_run())
