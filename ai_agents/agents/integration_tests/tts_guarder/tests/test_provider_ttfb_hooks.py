"""Public transport/SDK fixture checks for every second-stage provider hook."""

import sys
from importlib import import_module
from types import SimpleNamespace

import pytest

from .provider_ttfb_hooks import install_hook
from .provider_ttfb_hooks.reference import Reference


@pytest.fixture
def clock(monkeypatch):
    now = [0]
    monkeypatch.setattr(
        "tests.provider_ttfb_hooks.reference.time.monotonic_ns", lambda: now[0]
    )
    return now


def test_google_public_lazy_iterator(monkeypatch, clock):
    pytest.importorskip("ten_packages.extension.google_tts_python")
    module = import_module(
        "ten_packages.extension.google_tts_python.google_tts"
    )

    class Client:
        def streaming_synthesize(self, requests):
            clock[0] = 150_000_000
            list(requests)
            yield SimpleNamespace(audio_content=b"")
            clock[0] = 170_000_000
            yield SimpleNamespace(audio_content=b"audio")

    monkeypatch.setattr(module.texttospeech, "TextToSpeechClient", Client)
    with install_hook("google_tts_python", {}, monkeypatch) as reference:
        reference.begin_request("first")
        outputs = list(
            module.texttospeech.TextToSpeechClient().streaming_synthesize(
                [
                    SimpleNamespace(input=SimpleNamespace(text="")),
                    SimpleNamespace(input=SimpleNamespace(text="Hello")),
                ]
            )
        )
        assert [item.audio_content for item in outputs] == [b"", b"audio"]
        assert reference.elapsed_ms("first") == 20
    assert module.texttospeech.TextToSpeechClient is Client


@pytest.mark.asyncio
async def test_gemini_public_interactions_boundary(monkeypatch, clock):
    sdk = import_module("google.genai._gaos.google_genai")

    class Stream:
        def __init__(self, events, delay_ms):
            self.events = iter(events)
            self.delay_ms = delay_ms

        def __aiter__(self):
            return self

        async def __anext__(self):
            try:
                event = next(self.events)
            except StopIteration as exc:
                raise StopAsyncIteration from exc
            clock[0] += self.delay_ms * 1_000_000
            return event

        async def close(self):
            pass

    class Interactions:
        async def create(self, **kwargs):
            text = kwargs["input"][0]["content"][0]["text"]
            if not text:
                return Stream([], 5)
            delay_ms = 20 if text == "Hello" else 25
            return Stream(
                [
                    SimpleNamespace(
                        event_type="step.delta",
                        delta=SimpleNamespace(
                            type="audio",
                            data="base64-audio",
                        ),
                    )
                ],
                delay_ms,
            )

    original_create = Interactions.create
    monkeypatch.setattr(
        sdk,
        "AsyncGeminiNextGenInteractions",
        Interactions,
    )
    with install_hook("gemini_tts_python", {}, monkeypatch) as reference:
        interactions = Interactions()
        reference.begin_request("empty")
        empty = await interactions.create(
            input=[
                {
                    "type": "user_input",
                    "content": [{"type": "text", "text": ""}],
                }
            ],
            stream=True,
        )
        assert [event async for event in empty] == []
        assert reference.elapsed_ms("empty") is None

        reference.begin_request("first")
        clock[0] = 100_000_000
        outputs = await interactions.create(
            input=[
                {
                    "type": "user_input",
                    "content": [{"type": "text", "text": "Hello"}],
                }
            ],
            stream=True,
        )
        events = [event async for event in outputs]
        assert events[0].delta.data == "base64-audio"
        assert reference.elapsed_ms("first") == 20

        reference.begin_request("second")
        clock[0] = 200_000_000
        outputs = await interactions.create(
            input=[
                {
                    "type": "user_input",
                    "content": [{"type": "text", "text": "Again"}],
                }
            ],
            stream=True,
        )
        assert [event async for event in outputs]
        assert reference.elapsed_ms("second") == 25
    assert Interactions.create is original_create


def test_reference_uses_capture_request_and_ignores_empty_chunks(clock):
    reference = Reference()
    reference.begin_request("first")
    reference.capture("text")
    clock[0] = 5_000_000
    reference.capture("audio", b"")
    clock[0] = 20_000_000
    reference.capture("audio", b"audio")
    reference.begin_request("second")
    clock[0] = 100_000_000
    reference.capture("text")
    clock[0] = 125_000_000
    reference.capture("audio", b"audio")
    assert reference.sent == {} and reference.audio == {}
    assert reference.elapsed_ms("first") == 20
    assert reference.elapsed_ms("second") == 25


def test_azure_mock_reference_uses_sdk_timestamps(monkeypatch):
    from .provider_ttfb_hooks.azure import Hook

    class Function:
        def __init__(self, callback):
            self.callback = callback

        def __call__(self, *args):
            return self.callback(*args)

    count = [0]
    sent = [100_000_000, 200_000_000, 300_000_000]
    received = [120_000_000, 240_000_000, 330_000_000]
    library = SimpleNamespace(
        azure_mock_synthesis_count=Function(lambda: count[0]),
        azure_mock_text_sent_ns=Function(lambda index: sent[index]),
        azure_mock_first_audio_ns=Function(lambda index: received[index]),
    )
    monkeypatch.setattr(
        "tests.provider_ttfb_hooks.azure.ctypes.CDLL", lambda path: library
    )
    reference = Hook().install(
        None, None, {"ttfb_mock_sdk_library": "/mock/library"}
    )
    reference.begin_request("first")
    count[0] = (
        2  # First request had two text chunks; retain its first SDK call.
    )
    reference.begin_request("second")
    assert reference.elapsed_ms("first") == 20
    assert reference.elapsed_ms("second") == 30
    assert reference.elapsed_ms("missing") is None


def test_azure_live_sdk_is_not_claimed_as_independent_reference():
    from .provider_ttfb_hooks.azure import Hook

    with pytest.raises(ValueError, match="cannot be intercepted"):
        Hook().install(None, None, {})


@pytest.mark.asyncio
async def test_http_adapter_hook_tracks_input_and_first_audio(
    monkeypatch, clock
):
    from ten_ai_base.struct import TTS2HttpResponseEventType as Event

    from .provider_ttfb_hooks.http import HttpAdapterHook

    class Client:
        async def get(self, text, request_id):
            clock[0] = 150_000_000
            yield b"", Event.RESPONSE
            clock[0] = 170_000_000
            yield b"audio", Event.RESPONSE
            clock[0] = 270_000_000
            yield b"tail", Event.RESPONSE
            yield None, Event.END

    module = SimpleNamespace(Client=Client)
    monkeypatch.setattr(
        sys.modules[HttpAdapterHook.__module__], "import_module", lambda _: module
    )
    hook = HttpAdapterHook()
    hook.client_class = "Client"
    reference = Reference()
    reference.begin_request("first")
    hook.install(monkeypatch, reference, {})
    stream = Client().get("Hello", "first")
    outputs = [event async for event in stream]
    assert outputs == [
        (b"", Event.RESPONSE),
        (b"audio", Event.RESPONSE),
        (b"tail", Event.RESPONSE),
        (None, Event.END),
    ]
    assert reference.elapsed_ms("first") == 170


def test_cosy_hook_observes_sdk_pool_reuse(monkeypatch, clock):
    from .provider_ttfb_hooks.cosy import Hook
    pytest.importorskip("ten_packages.extension.cosy_tts_python")

    received = []

    class Synthesizer:
        def streaming_call(self, text):
            clock[0] = 20_000_000
            self.callback.on_data(b"audio")

    class Pool:
        def __init__(self):
            self.synthesizer = Synthesizer()

        def borrow_synthesizer(self, callback):
            self.synthesizer.callback = callback
            return self.synthesizer

    module = SimpleNamespace(
        SpeechSynthesizer=Synthesizer,
        SpeechSynthesizerObjectPool=Pool,
        ResultCallback=object,
    )
    monkeypatch.setattr(
        "tests.provider_ttfb_hooks.cosy.import_module", lambda name: module
    )
    pool = (
        Pool()
    )  # The instance predates hook installation, as in the SDK pool.
    reference = Reference()
    reference.begin_request("first")
    Hook().install(monkeypatch, reference, {})
    pool.borrow_synthesizer(callback=SimpleNamespace(on_data=received.append))
    pool.synthesizer.streaming_call("Hello")
    assert received == [b"audio"]
    assert reference.elapsed_ms("first") == 20


def test_cosy_hook_binds_late_audio_to_original_callback(monkeypatch, clock):
    from .provider_ttfb_hooks.cosy import Hook
    pytest.importorskip("ten_packages.extension.cosy_tts_python")

    class Synthesizer:
        def streaming_call(self, text):
            self.callback.on_data(text.encode())

    class Pool:
        def __init__(self):
            self.synthesizer = Synthesizer()

        def borrow_synthesizer(self, callback):
            self.synthesizer.callback = callback
            return self.synthesizer

    module = SimpleNamespace(
        SpeechSynthesizer=Synthesizer,
        SpeechSynthesizerObjectPool=Pool,
        ResultCallback=object,
    )
    monkeypatch.setattr(
        "tests.provider_ttfb_hooks.cosy.import_module", lambda name: module
    )
    pool = Pool()
    reference = Reference()
    Hook().install(monkeypatch, reference, {})

    reference.begin_request("first")
    old_callback = pool.borrow_synthesizer(
        callback=SimpleNamespace(request_id="first", on_data=lambda data: None)
    ).callback
    reference.capture("text", "first")
    clock[0] = 20_000_000
    old_callback.on_data(b"old-audio")

    reference.begin_request("second")
    new_callback = pool.borrow_synthesizer(
        callback=SimpleNamespace(request_id="second", on_data=lambda data: None)
    ).callback
    reference.capture("text", "second")
    clock[0] = 30_000_000
    old_callback.on_data(b"late-old-audio")
    assert reference.elapsed_ms("second") is None
    new_callback.on_data(b"new-audio")
    assert reference.elapsed_ms("first") == 20
    assert reference.elapsed_ms("second") == 30


@pytest.mark.asyncio
async def test_breeze_http_adapter_hook_tracks_input_and_first_audio(
    monkeypatch, clock
):
    from .provider_ttfb_hooks.breeze import Hook
    from ten_ai_base.struct import TTS2HttpResponseEventType as Event
    from ten_packages.extension.breeze_tts_python.breeze_tts import (
        BreezeTTSClient,
    )

    async def fake_get(self, text, request_id):
        clock[0] = 150_000_000
        yield b"", Event.RESPONSE
        clock[0] = 170_000_000
        yield b"audio", Event.RESPONSE

    monkeypatch.setattr(BreezeTTSClient, "get", fake_get)
    with install_hook("breeze_tts_python", {}, monkeypatch) as reference:
        reference.begin_request("first")
        client = BreezeTTSClient.__new__(BreezeTTSClient)
        seen = []
        async for audio, event in client.get("Hello", "first"):
            seen.append((audio, event))
        assert seen == [(b"", Event.RESPONSE), (b"audio", Event.RESPONSE)]
        # The empty chunk at 150 ms is ignored; the first real audio is at 170 ms.
        assert reference.elapsed_ms("first") == 170

    assert BreezeTTSClient.get is fake_get


def _typecast_client_class():
    pytest.importorskip("ten_packages.extension.typecast_tts_python")
    from ten_packages.extension.typecast_tts_python.typecast_tts import (
        TypecastTTSClient,
    )

    return TypecastTTSClient


def test_typecast_hook_tracks_two_requests_and_restores(monkeypatch, clock):
    import asyncio

    from ten_ai_base.struct import TTS2HttpResponseEventType as Event

    client_class = _typecast_client_class()

    async def fake_get(self, text, request_id):
        if not text.strip():
            yield None, Event.END
            return
        clock[0] += 30_000_000
        # The streamed WAV header alone yields no PCM.
        yield b"", Event.RESPONSE
        clock[0] += 20_000_000
        yield b"audio", Event.RESPONSE
        clock[0] += 100_000_000
        yield b"tail", Event.RESPONSE
        yield None, Event.END

    async def collect(client, text, request_id):
        return [event async for event in client.get(text, request_id)]

    monkeypatch.setattr(client_class, "get", fake_get)
    with install_hook("typecast_tts_python", {}, monkeypatch) as reference:
        client = client_class.__new__(client_class)
        reference.begin_request("first")
        clock[0] = 100_000_000
        first = asyncio.run(collect(client, "Hello world.", "first"))
        clock[0] += 5_000_000
        assert asyncio.run(collect(client, "", "first")) == [(None, Event.END)]
        # The second request is one final text; it starts its own clock.
        reference.begin_request("second")
        clock[0] = 1_000_000_000
        second = asyncio.run(collect(client, "Hello again.", "second"))
        assert (
            first
            == second
            == [
                (b"", Event.RESPONSE),
                (b"audio", Event.RESPONSE),
                (b"tail", Event.RESPONSE),
                (None, Event.END),
            ]
        )
        assert reference.elapsed_ms("first") == 50
        assert reference.elapsed_ms("second") == 50
        assert reference.elapsed_ms("missing") is None

    assert client_class.get is fake_get


def _wav(frames, rate):
    import io
    import wave

    out = io.BytesIO()
    with wave.open(out, "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(rate)
        wav.writeframes(b"\x01\x00" * frames)
    return out.getvalue()


async def _typecast_local_server(header_delay, audio_delay):
    """A local Typecast API: streamed WAV and the timestamps endpoint."""
    import asyncio
    import base64

    web = pytest.importorskip("aiohttp.web")

    async def stream(request):
        response = web.StreamResponse()
        await response.prepare(request)
        wav = _wav(1600, 32000)
        await asyncio.sleep(header_delay)
        await response.write(wav[:44])
        await asyncio.sleep(audio_delay)
        await response.write(wav[44:])
        await response.write_eof()
        return response

    async def timestamps(request):
        await asyncio.sleep(header_delay + audio_delay)
        return web.json_response(
            {
                "audio": base64.b64encode(_wav(4410, 44100)).decode(),
                "audio_format": "wav",
                "audio_duration": 0.1,
                "words": [{"text": "hello", "start": 0.0, "end": 0.1}],
            }
        )

    app = web.Application()
    app.router.add_post("/v1/text-to-speech/stream", stream)
    app.router.add_post("/v1/text-to-speech/with-timestamps", timestamps)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    return runner, f"http://127.0.0.1:{port}"


@pytest.mark.parametrize("enable_words", [False, True])
def test_typecast_hook_on_real_client_and_local_http(monkeypatch, enable_words):
    """The real adapter and SDK over local HTTP; no provider request."""
    import asyncio

    asyncio.run(_typecast_local_scenario(monkeypatch, enable_words))


async def _typecast_local_scenario(monkeypatch, enable_words):
    import asyncio
    from unittest.mock import MagicMock

    from ten_ai_base.struct import TTS2HttpResponseEventType as Event

    client_class = _typecast_client_class()
    from ten_packages.extension.typecast_tts_python.config import (
        TypecastTTSConfig,
    )

    original_get = client_class.get
    runner, url = await _typecast_local_server(0.03, 0.08)
    try:
        config = TypecastTTSConfig(
            params={
                "api_key": "placeholder",
                "voice_id": "tc_local",
                "model": "ssfm-v30",
                "url": url,
            },
            enable_words=enable_words,
        )
        config.update_params()
        client = client_class(config, MagicMock())
        with install_hook("typecast_tts_python", {}, monkeypatch) as reference:
            reference.begin_request("first")
            first = [event async for event in client.get("Hello.", "first")]
            [event async for event in client.get("   ", "first")]
            await asyncio.sleep(0.3)
            reference.begin_request("second")
            second = [event async for event in client.get("Again.", "second")]
            await client.clean()
            for events in (first, second):
                assert events[-1] == (None, Event.END)
                assert b"".join(a for a, e in events if a) == b"\x01\x00" * (
                    3200 if enable_words else 1600
                )
            # Neither the header-only chunk nor the response headers end
            # the interval; the server holds the audio for 110 ms.
            for request_id in ("first", "second"):
                elapsed = reference.elapsed_ms(request_id)
                assert elapsed is not None and 110 <= elapsed < 300
        assert client_class.get is original_get
    finally:
        await runner.cleanup()
