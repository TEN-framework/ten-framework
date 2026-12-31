#
# This file is part of TEN Framework.
# Licensed under the Apache License, Version 2.0.
# See the LICENSE file in the root directory of this source tree.
#
"""Capture Seed TTS 3.0 alignment events before TEN conversion."""

import base64
from fractions import Fraction
from importlib import import_module

from .base import ReferenceWord, RequestTimingReference

CLIENT_MODULE = "ten_packages.extension.bytedance_seed_3.bytedance_seed_3"


class ByteDanceSeed3TimingHook:
    """Preserve provider word offsets and decoded PCM byte count."""

    def __init__(self):
        self.request_id = None
        self.sample_rate = 0
        self.channels = 1
        self.pcm_bytes = 0
        self.groups = []
        self.error = None
        self.active = False

    def install(self, monkeypatch, config):
        module = import_module(CLIENT_MODULE)
        original = module.BytedanceSeed3Client._handle_event
        hook = self

        async def _handle_event(client, event):
            hook._capture(event)
            return await original(client, event)

        monkeypatch.setattr(
            module.BytedanceSeed3Client,
            "_handle_event",
            _handle_event,
        )
        params = config.get("params") or {}
        output_format = params.get("output_format") or {}
        self.sample_rate = int(
            output_format.get("sample_rate") or config.get("sample_rate") or 24000
        )
        self.channels = 1

    def _capture(self, event):
        if not self.active:
            return
        try:
            event_name = event.get("event")
            if event_name == "audio":
                encoded = event.get("audio")
                if isinstance(encoded, str):
                    self.pcm_bytes += len(base64.b64decode(encoded, validate=True))
            elif event_name == "alignment":
                self._capture_alignment(event)
        except (TypeError, ValueError) as error:
            self.error = "ByteDance Seed 3.0 capture failed: " + type(error).__name__

    def _capture_alignment(self, event):
        words = []
        for item in event.get("words") or []:
            start_sec = float(item.get("startTime", 0.0))
            end_sec = float(item.get("endTime", start_sec))
            start_ms = int(start_sec * 1000)
            end_ms = int(end_sec * 1000)
            words.append(
                ReferenceWord(
                    str(item.get("word", "")),
                    Fraction(start_ms),
                    Fraction(end_ms),
                )
            )
        if words:
            self.groups.append(tuple(words))

    def begin_request(self, request_id):
        self.request_id = request_id
        self.pcm_bytes = 0
        self.groups = []
        self.error = None
        self.active = True

    def reference(self, request_id):
        self.active = False
        error = self.error
        if request_id != self.request_id:
            error = "ByteDance Seed 3.0 capture belongs to another request"
        if self.pcm_bytes == 0 or not self.groups:
            error = error or "ByteDance Seed 3.0 reference has no provider data"
        return RequestTimingReference(
            "ByteDance Seed 3.0",
            self.sample_rate,
            self.channels,
            self.pcm_bytes,
            tuple(self.groups),
            error,
        )
