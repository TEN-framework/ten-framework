"""Observe Typecast HTTP adapter request and audio boundaries.

The Typecast SDK owns its aiohttp session and socket, so the observable public
boundary is the adapter's ``get()``: its call with nonempty text, then its
first nonempty audio ``RESPONSE``. This is the interval the HTTP base reports
as TTFB. It includes SDK request validation, connection reuse or setup, the
HTTP round trip, WAV header removal and, with ``enable_words``, the
non-streaming synthesis of the whole segment plus its 44.1 kHz to 32 kHz
conversion. It is not a socket-level latency measurement.
"""

from .http import HttpAdapterHook


class Hook(HttpAdapterHook):
    module_name = "ten_packages.extension.typecast_tts_python.typecast_tts"
    client_class = "TypecastTTSClient"
