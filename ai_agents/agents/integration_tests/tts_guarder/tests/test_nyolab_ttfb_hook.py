"""NyoLab NRSP wire fixtures for the independent TTFB observer."""

import json
import struct

from .ttfb_reference import TTFBReference
from .ttfb_hooks.nyolab import NyoLabObserver


def text(request_id, value="Kumusta."):
    return json.dumps(
        {"type": "text", "request_id": request_id, "text": value, "end": False}
    )


def audio_start(request_id, seq):
    return json.dumps(
        {
            "type": "audio_start",
            "request_id": request_id,
            "request_seq": seq,
            "sample_rate": 24000,
        }
    )


def audio(seq, pcm=b"\x01\x00"):
    return struct.pack(">II", seq, 0) + pcm


def _clock(monkeypatch):
    now = [0]
    monkeypatch.setattr(
        "tests.ttfb_hooks.base.time.monotonic_ns", lambda: now[0]
    )
    return now


def test_times_first_text_to_first_nonempty_audio(monkeypatch):
    now = _clock(monkeypatch)
    reference = TTFBReference()
    observer = NyoLabObserver(reference)
    for seq, request in enumerate(["first", "second"], start=1):
        reference.begin_request(request)
        now[0] += 150_000_000  # Connection setup is outside the interval.
        observer.observe_send(text(request, " "))
        observer.observe_send(text(request))
        now[0] += 5_000_000
        observer.observe_send(text(request))
        observer.observe_receive(audio_start(request, seq))
        observer.observe_receive(audio(seq, b""))
        now[0] += 15_000_000
        observer.observe_receive(audio(seq))
        now[0] += 100_000_000
        observer.observe_receive(audio(seq))
        assert reference.elapsed_ms(request) == 20


def test_ignores_control_frames(monkeypatch):
    now = _clock(monkeypatch)
    reference = TTFBReference()
    observer = NyoLabObserver(reference)
    reference.begin_request("request")
    observer.observe_send(json.dumps({"type": "flush", "request_id": "x"}))
    observer.observe_send(json.dumps({"type": "close"}))
    now[0] = 10_000_000
    observer.observe_send(text("request"))
    observer.observe_receive(
        json.dumps({"type": "audio_end", "request_id": "request"})
    )
    assert reference.elapsed_ms("request") is None
    observer.observe_receive(audio_start("request", 7))
    now[0] = 30_000_000
    observer.observe_receive(audio(7))
    assert reference.elapsed_ms("request") == 20


def test_stale_request_audio_does_not_complete_new_request(monkeypatch):
    now = _clock(monkeypatch)
    reference = TTFBReference()
    observer = NyoLabObserver(reference)
    reference.begin_request("old")
    observer.observe_send(text("old"))
    observer.observe_receive(audio_start("old", 1))
    reference.begin_request("new")
    observer.observe_send(text("new"))
    now[0] = 10_000_000
    observer.observe_receive(audio(1))
    assert reference.elapsed_ms("new") is None
    observer.observe_receive(audio_start("new", 2))
    now[0] = 20_000_000
    observer.observe_receive(audio(2))
    assert reference.elapsed_ms("new") == 20
