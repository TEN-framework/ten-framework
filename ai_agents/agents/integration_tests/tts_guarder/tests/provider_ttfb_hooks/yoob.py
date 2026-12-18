"""Observe yoob HTTP adapter request and audio boundaries."""

from .http import HttpAdapterHook


class Hook(HttpAdapterHook):
    module_name = "ten_packages.extension.yoob_tts_python.yoob_tts"
    client_class = "YoobTTSClient"
