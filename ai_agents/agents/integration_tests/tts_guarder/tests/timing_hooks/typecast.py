#
# This file is part of TEN Framework.
# Licensed under the Apache License, Version 2.0.
# See the LICENSE file in the root directory of this source tree.
#
"""Capture Typecast's word timestamps from its with-timestamps responses.

With ``enable_words`` the extension calls Typecast's non-streaming
``/v1/text-to-speech/with-timestamps`` endpoint once per text segment. The SDK
creates its own aiohttp session, so the hook replaces only the SDK client
module's ``aiohttp`` binding and observes the response JSON of that endpoint
as the SDK reads it: base64 WAV audio plus word ``start``/``end`` seconds
relative to the segment. Capture keeps the untouched JSON; decoding and time
conversion run in ``reference()``.
"""

import base64
import binascii
import io
import wave
from fractions import Fraction
from importlib import import_module
from threading import RLock

from .base import ReferenceWord, RequestTimingReference

CLIENT_MODULE = "typecast.async_client"
DEFAULT_URL = "https://api.typecast.ai"
TIMESTAMPS_PATH = "/v1/text-to-speech/with-timestamps"
# Typecast's streaming endpoint is 32 kHz PCM16 mono, and the extension keeps
# that output format with word timestamps enabled. The timestamps endpoint
# returns 44.1 kHz WAV, so its frames are mapped onto this clock.
OUTPUT_SAMPLE_RATE = 32000
OUTPUT_CHANNELS = 1
SAMPLE_WIDTH = 2


def timestamps_url(config):
    """The endpoint the client posts to: ``params.url`` wins over ``url``."""
    params = (config or {}).get("params") or {}
    base = params.get("url") or (config or {}).get("url") or DEFAULT_URL
    return str(base).rstrip("/") + TIMESTAMPS_PATH


def resampled_samples(frames, source_rate, target_rate):
    """Samples at ``target_rate`` that cover ``frames`` source samples.

    Output samples sit on the target clock from the first source sample up to
    the last one, which is the count a linear rate converter produces.
    """
    if frames <= 0:
        return 0
    if source_rate == target_rate:
        return frames
    return (frames - 1) * target_rate // source_rate + 1


class TypecastTimingHook:
    """Keep an independent provider timing reference for each guarder request."""

    def __init__(self):
        self.lock = RLock()
        self.request_id = None
        self.url = timestamps_url({})
        self.responses = []
        self.error = None

    def install(self, monkeypatch, config):
        module = import_module(CLIENT_MODULE)
        self.url = timestamps_url(config)
        monkeypatch.setattr(
            module, "aiohttp", _AiohttpProxy(module.aiohttp, self)
        )

    def begin_request(self, request_id):
        with self.lock:
            self.request_id = request_id
            self.responses = []
            self.error = None

    def current_request(self):
        with self.lock:
            return self.request_id

    def observe_receive(self, payload, request_id):
        """Record one response body as the SDK read it, for its request."""
        with self.lock:
            if request_id == self.request_id:
                self.responses.append(payload)

    def reference(self, request_id):
        with self.lock:
            responses = list(self.responses)
            error = self.error
            if request_id != self.request_id:
                error = "Typecast capture belongs to another request"
        captions = []
        pcm_bytes = 0
        offset_ms = Fraction(0)
        previous_end = None
        try:
            for payload in responses:
                frames, rate = _wav_frames(payload)
                words = []
                for item in payload.get("words") or []:
                    start = offset_ms + Fraction(str(item["start"])) * 1000
                    end = offset_ms + Fraction(str(item["end"])) * 1000
                    if previous_end is not None:
                        words.append(
                            ReferenceWord(" ", previous_end, previous_end)
                        )
                    words.append(ReferenceWord(str(item["text"]), start, end))
                    previous_end = end
                if words:
                    captions.append(tuple(words))
                samples = resampled_samples(frames, rate, OUTPUT_SAMPLE_RATE)
                pcm_bytes += samples * SAMPLE_WIDTH * OUTPUT_CHANNELS
                offset_ms += Fraction(samples * 1000, OUTPUT_SAMPLE_RATE)
        except (
            TypeError,
            ValueError,
            KeyError,
            EOFError,
            AttributeError,
            binascii.Error,
            wave.Error,
        ) as capture_error:
            error = error or (
                "Typecast capture failed: " + type(capture_error).__name__
            )
        return RequestTimingReference(
            "Typecast",
            OUTPUT_SAMPLE_RATE,
            OUTPUT_CHANNELS,
            pcm_bytes,
            tuple(captions),
            error,
        )


def _wav_frames(payload):
    if payload.get("audio_format") != "wav":
        raise ValueError("Typecast audio is not WAV")
    audio = base64.b64decode(payload["audio"], validate=True)
    with wave.open(io.BytesIO(audio)) as wav:
        if wav.getsampwidth() != SAMPLE_WIDTH:
            raise ValueError("Typecast audio is not 16-bit")
        return wav.getnframes(), wav.getframerate()


class _AiohttpProxy:
    """The SDK module's ``aiohttp`` with an observed ``ClientSession``."""

    def __init__(self, aiohttp, hook):
        self._aiohttp = aiohttp
        self._hook = hook

    def ClientSession(self, *args, **kwargs):  # pylint: disable=invalid-name
        return _SessionProxy(
            self._aiohttp.ClientSession(*args, **kwargs), self._hook
        )

    def __getattr__(self, name):
        return getattr(self._aiohttp, name)


class _SessionProxy:
    def __init__(self, session, hook):
        self._session = session
        self._hook = hook

    def post(self, url, *args, **kwargs):
        request = self._session.post(url, *args, **kwargs)
        if str(url) != self._hook.url:
            return request
        return _ObservedRequest(
            request, self._hook, self._hook.current_request()
        )

    def __getattr__(self, name):
        return getattr(self._session, name)


class _ObservedRequest:
    def __init__(self, request, hook, request_id):
        self._request = request
        self._hook = hook
        self._request_id = request_id

    async def __aenter__(self):
        response = await self._request.__aenter__()
        return _ObservedResponse(response, self._hook, self._request_id)

    async def __aexit__(self, *exc_info):
        return await self._request.__aexit__(*exc_info)


class _ObservedResponse:
    def __init__(self, response, hook, request_id):
        self._response = response
        self._hook = hook
        self._request_id = request_id

    async def json(self, *args, **kwargs):
        payload = await self._response.json(*args, **kwargs)
        if self._response.status == 200:
            self._hook.observe_receive(payload, self._request_id)
        return payload

    def __getattr__(self, name):
        return getattr(self._response, name)
