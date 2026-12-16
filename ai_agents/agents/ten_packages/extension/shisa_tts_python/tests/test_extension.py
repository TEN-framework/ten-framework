#
# This file is part of TEN Framework, an open source project.
# Licensed under the Apache License, Version 2.0.
# See the LICENSE file for more information.
#
"""End-to-end extension tests against a local Shisa WebSocket stand-in."""

import importlib
import json
import os
import threading
from typing import Callable

from ten_ai_base.struct import TTSFlush, TTSTextInput
from ten_runtime import Data, ExtensionTester, TenEnvTester

from .mock_server import MockShisaTTSServer, Speak

PCM = b"\x10\x00\x20\x00" * 2400  # 9600 bytes = 200 ms at 24 kHz


class Recorder(ExtensionTester):
    """Send scripted inputs and record every output in arrival order."""

    def __init__(
        self,
        inputs: list[TTSTextInput | TTSFlush],
        done: Callable[["Recorder"], bool],
        on_first_audio: (
            Callable[["Recorder", TenEnvTester], None] | None
        ) = None,
        after_flush: list[TTSTextInput] | None = None,
    ) -> None:
        super().__init__()
        self.inputs = inputs
        self.done = done
        self.on_first_audio = on_first_audio
        self.after_flush = after_flush or []
        self.events: list[tuple[str, dict]] = []
        self.audio = bytearray()
        self.sample_rates: set[int] = set()
        self._stopped = False
        self._lock = threading.Lock()

    def on_start(self, ten_env: TenEnvTester) -> None:
        for item in self.inputs:
            send(ten_env, item)
        ten_env.on_start_done()

    def _check(self, ten_env: TenEnvTester) -> None:
        if not self._stopped and self.done(self):
            self._stopped = True
            ten_env.stop_test()

    def on_data(self, ten_env: TenEnvTester, data) -> None:
        payload, _ = data.get_property_to_json("")
        name = data.get_name()
        with self._lock:
            self.events.append((name, json.loads(payload or "{}")))
        if name == "tts_flush_end":
            for item in self.after_flush:
                send(ten_env, item)
        self._check(ten_env)

    def on_audio_frame(self, ten_env: TenEnvTester, audio_frame) -> None:
        buf = audio_frame.lock_buf()
        try:
            first = not self.audio
            self.audio.extend(bytes(buf))
        finally:
            audio_frame.unlock_buf(buf)
        self.sample_rates.add(audio_frame.get_sample_rate())
        with self._lock:
            self.events.append(("pcm_frame", {}))
        if first and self.on_first_audio:
            self.on_first_audio(self, ten_env)
        self._check(ten_env)

    def names(self) -> list[str]:
        return [name for name, _ in self.events if name != "metrics"]

    def of(self, name: str) -> list[dict]:
        return [payload for event, payload in self.events if event == name]

    def ttfb(self) -> list[dict]:
        return [m for m in self.of("metrics") if "ttfb" in m.get("metrics", {})]


def send(ten_env: TenEnvTester, item: TTSTextInput | TTSFlush) -> None:
    name = "tts_text_input" if isinstance(item, TTSTextInput) else "tts_flush"
    data = Data.create(name)
    data.set_property_from_json(None, item.model_dump_json())
    ten_env.send_data(data)


def config(url: str, **extra) -> str:
    params = {"api_key": "shsk:test", "voice_id": "voice-1"}
    params.update(extra.pop("params", {}))
    return json.dumps({"url": url, "params": params, **extra})


def ended(count: int = 1) -> Callable[[Recorder], bool]:
    return lambda rec: len(rec.of("tts_audio_end")) >= count


def text(request_id: str, value: str, end: bool = True) -> TTSTextInput:
    return TTSTextInput(
        request_id=request_id,
        text=value,
        text_input_end=end,
        metadata={"session_id": "s1", "turn_id": 1},
    )


def run(recorder: Recorder, cfg: str) -> Recorder:
    recorder.set_test_mode_single("shisa_tts_python", cfg)
    recorder.run()
    return recorder


def test_package_import_registers_the_addon():
    module = importlib.import_module(__package__.rsplit(".", 1)[0])
    assert hasattr(module, "addon")


def test_request_emits_ordered_lifecycle_duration_and_ttfb():
    with MockShisaTTSServer() as server:
        server.speaks.append(Speak(chunks=[PCM[:4801], PCM[4801:]]))
        rec = run(
            Recorder([text("r1", "こんにちは")], ended()), config(server.url)
        )

    lifecycle = {"tts_audio_start", "tts_audio_end", "error"}
    names = [n for n in rec.names() if n in lifecycle]
    assert names == ["tts_audio_start", "tts_audio_end"]
    assert rec.names().index("tts_audio_start") < rec.names().index("pcm_frame")
    assert bytes(rec.audio) == PCM
    assert rec.sample_rates == {24000}
    end = rec.of("tts_audio_end")[0]
    assert end["request_id"] == "r1"
    assert end["request_total_audio_duration_ms"] == 200
    assert end["reason"] == 1
    assert len(rec.ttfb()) == 1
    assert rec.ttfb()[0]["vendor"] == "shisa"
    statuses = [s.get("current") for s in rec.of("connection_status_changed")]
    assert statuses[:2] == ["connecting", "connected"]


def test_vendor_metadata_reports_a_redacted_key():
    with MockShisaTTSServer() as server:
        server.speaks.append(Speak(chunks=[PCM]))
        rec = run(Recorder([text("r1", "hello")], ended()), config(server.url))
    vendor = rec.of("tts_audio_end")[0]["metadata"]["vendor_metadata"]
    assert vendor["key"] and "shsk:test" not in vendor["key"]
    assert vendor["voice_id"] == "voice-1"
    assert vendor["sample_rate"] == 24000


def test_configured_override_rate_reaches_audio_frames():
    with MockShisaTTSServer() as server:
        server.speaks.append(Speak(chunks=[PCM]))
        rec = run(
            Recorder([text("r1", "hello")], ended()),
            config(server.url, params={"sample_rate": 16000}),
        )
    assert rec.sample_rates == {16000}
    assert server.received[0]["session"]["sample_rate"] == 16000
    assert rec.of("tts_audio_end")[0]["request_total_audio_duration_ms"] == 300


def test_appended_input_shares_one_audio_lifecycle():
    with MockShisaTTSServer() as server:
        server.speaks.extend([Speak(chunks=[PCM]), Speak(chunks=[PCM])])
        rec = run(
            Recorder(
                [text("r1", "first part.", end=False), text("r1", "second.")],
                ended(),
            ),
            config(server.url),
        )
    assert server.speak_texts() == ["first part.", "second."]
    assert len(rec.of("tts_audio_start")) == 1
    assert len(rec.of("tts_audio_end")) == 1
    assert rec.of("tts_audio_end")[0]["request_total_audio_duration_ms"] == 400
    assert len(rec.ttfb()) == 1
    assert server.overlapping_speaks == 0


def test_sequential_request_ids_each_complete_with_their_own_ttfb():
    with MockShisaTTSServer() as server:
        server.speaks.extend([Speak(chunks=[PCM]), Speak(chunks=[PCM])])
        rec = run(
            Recorder([text("r1", "one"), text("r2", "two")], ended(2)),
            config(server.url),
        )
    assert [e["request_id"] for e in rec.of("tts_audio_end")] == ["r1", "r2"]
    assert [e["request_id"] for e in rec.of("tts_audio_start")] == ["r1", "r2"]
    assert len(rec.ttfb()) == 2
    durations = [
        e["request_total_audio_duration_ms"] for e in rec.of("tts_audio_end")
    ]
    assert durations == [200, 200]
    assert server.sessions == 1


def test_fatal_failure_ends_the_request_and_later_requests_fail_fast():
    with MockShisaTTSServer() as server:
        server.speaks.extend(
            [Speak(error="service_access_denied"), Speak(chunks=[PCM])]
        )
        rec = run(
            Recorder(
                [text("r1", "broken", end=False), text("r2", "works")],
                ended(2),
            ),
            config(server.url),
        )
    error = rec.of("error")[0]
    assert error["id"] == "r1" and error["code"] == -1000
    assert error["vendor_info"]["vendor"] == "shisa"
    assert error["vendor_info"]["code"] == "service_access_denied"
    ends = rec.of("tts_audio_end")
    # Access errors latch: r2 still gets exactly one end, but is never sent,
    # because the same key would be refused again.
    assert [(e["request_id"], e["reason"]) for e in ends] == [
        ("r1", 3),
        ("r2", 3),
    ]
    assert server.speak_texts() == ["broken"]
    assert [e["code"] for e in rec.of("error")] == [-1000, -1000]


def test_non_fatal_error_with_input_end_ends_the_request_once():
    with MockShisaTTSServer() as server:
        server.speaks.append(Speak(error="rate_limited"))
        rec = run(Recorder([text("r1", "hello")], ended()), config(server.url))
    errors = rec.of("error")
    assert len(errors) == 1 and errors[0]["code"] == 1000
    assert errors[0]["vendor_info"]["code"] == "rate_limited"
    assert [e["reason"] for e in rec.of("tts_audio_end")] == [3]


def test_invalid_key_is_fatal_and_ends_the_request():
    with MockShisaTTSServer() as server:
        server.reject_status = 401
        rec = run(Recorder([text("r1", "hello")], ended()), config(server.url))
    fatal = [e for e in rec.of("error") if e["code"] == -1000]
    assert fatal
    assert "invalid_token" in json.dumps(fatal)
    assert "shsk:test" not in json.dumps(rec.events)
    assert rec.of("tts_audio_end")[0]["reason"] == 3


def test_missing_key_reports_one_fatal_init_error():
    rec = Recorder([], lambda r: bool(r.of("error")))
    rec.set_test_mode_single(
        "shisa_tts_python", json.dumps({"params": {"api_key": ""}})
    )
    rec.run()
    errors = rec.of("error")
    assert len(errors) == 1 and errors[0]["code"] == -1000
    assert "api_key" in errors[0]["message"]


def test_empty_text_completes_without_audio():
    with MockShisaTTSServer() as server:
        rec = run(Recorder([text("r1", "  ")], ended()), config(server.url))
    assert not rec.audio
    assert not server.speak_texts()
    assert rec.of("tts_audio_end")[0]["request_id"] == "r1"


def test_flush_interrupts_drops_late_audio_and_next_request_works():
    def flush_on_first_audio(rec: Recorder, ten_env: TenEnvTester) -> None:
        send(ten_env, TTSFlush(flush_id="f1"))

    with MockShisaTTSServer() as server:
        server.speaks.extend(
            [
                Speak(chunks=[PCM[:960]] * 20, chunk_delay_s=0.05),
                Speak(chunks=[PCM]),
            ]
        )
        rec = run(
            Recorder(
                [text("r1", "long text")],
                ended(2),
                on_first_audio=flush_on_first_audio,
                after_flush=[text("r2", "after flush")],
            ),
            config(server.url),
        )
    names = rec.names()
    ends = rec.of("tts_audio_end")
    assert [(e["request_id"], e["reason"]) for e in ends] == [
        ("r1", 2),
        ("r2", 1),
    ]
    flush_index = names.index("tts_flush_end")
    assert names.index("tts_audio_end") < flush_index
    r2_start = [
        i for i, (n, p) in enumerate(rec.events) if n == "tts_audio_start"
    ][1]
    late = [
        n
        for n, _ in rec.events[
            [i for i, (n, _) in enumerate(rec.events) if n == "tts_flush_end"][
                0
            ] : r2_start
        ]
        if n == "pcm_frame"
    ]
    assert not late
    assert server.sessions == 2


def test_dump_writes_exactly_the_emitted_audio(tmp_path):
    with MockShisaTTSServer() as server:
        server.speaks.append(Speak(chunks=[PCM[:3], PCM[3:]]))
        rec = run(
            Recorder([text("dump-1", "hello")], ended()),
            config(server.url, dump=True, dump_path=str(tmp_path)),
        )
    with open(os.path.join(tmp_path, "shisa_dump_dump-1.pcm"), "rb") as dump:
        assert dump.read() == bytes(rec.audio) == PCM


def test_dump_name_cannot_escape_the_dump_path(tmp_path):
    dump_dir = tmp_path / "dump"
    with MockShisaTTSServer() as server:
        server.speaks.append(Speak(chunks=[PCM]))
        rec = run(
            Recorder([text("../escape", "hello")], ended()),
            config(server.url, dump=True, dump_path=str(dump_dir)),
        )
    assert os.listdir(tmp_path) == ["dump"]
    with open(dump_dir / "shisa_dump____escape.pcm", "rb") as dump:
        assert dump.read() == bytes(rec.audio) == PCM


def test_dump_disabled_creates_no_file(tmp_path):
    with MockShisaTTSServer() as server:
        server.speaks.append(Speak(chunks=[PCM]))
        run(
            Recorder([text("r1", "hello")], ended()),
            config(server.url, dump_path=str(tmp_path)),
        )
    assert not os.listdir(tmp_path)
