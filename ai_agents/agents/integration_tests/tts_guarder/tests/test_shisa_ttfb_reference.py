"""Shisa control events must not count as audio."""

import json

from .ttfb_reference import TTFBReference
from .ttfb_hooks.shisa import ShisaObserver


def speak(text, speak_id="s1"):
    return json.dumps({"type": "tts.speak", "id": speak_id, "text": text})


def event(kind, **fields):
    return json.dumps({"type": kind, **fields})


def test_shisa_reference_counts_speak_to_first_binary_audio(monkeypatch):
    clock = [0]
    monkeypatch.setattr(
        "tests.ttfb_hooks.base.time.monotonic_ns", lambda: clock[0]
    )
    reference = TTFBReference()
    observer = ShisaObserver(reference)
    observer.observe_send(event("session.update", session={"voice_id": "v"}))
    observer.observe_receive(event("session.created"))

    # Two sequential requests on the same session.
    for index, request_id in enumerate(["first", "second"]):
        reference.begin_request(request_id)
        clock[0] += 100_000_000
        observer.observe_send(speak("   ", f"e{index}"))
        clock[0] += 50_000_000
        observer.observe_send(speak("こんにちは。", f"s{index}"))
        observer.observe_receive(event("tts.audio.start", sample_rate=24000))
        observer.observe_receive(b"")
        clock[0] += 30_000_000
        observer.observe_receive(b"\x01\x00" * 2400)
        clock[0] += 80_000_000
        observer.observe_receive(b"\x02\x00" * 2400)
        observer.observe_receive(event("tts.audio.done"))
        observer.observe_receive(event("tts.usage"))
        assert reference.elapsed_ms(request_id) == 30


def test_shisa_reference_is_isolated_per_connection(monkeypatch):
    clock = [0]
    monkeypatch.setattr(
        "tests.ttfb_hooks.base.time.monotonic_ns", lambda: clock[0]
    )
    reference = TTFBReference()
    old_socket = ShisaObserver(reference)
    new_socket = ShisaObserver(reference)

    reference.begin_request("first")
    old_socket.observe_send(speak("一つ目。"))
    # The session closed under the request; it is resent on a new one.
    clock[0] += 40_000_000
    new_socket.observe_send(speak("一つ目。"))
    clock[0] += 25_000_000
    new_socket.observe_receive(b"\x01\x00" * 2400)
    # Audio on a session with no request is never attributed to a request.
    ShisaObserver(reference).observe_receive(b"\x01\x00" * 2400)

    assert reference.elapsed_ms("first") == 65
