"""Additional provider hooks used by the shared guarder TTFB entry point."""

from contextlib import contextmanager
from importlib import import_module

from .reference import Reference

HOOKS = {
    "azure_tts": "azure",
    "gemini_tts_python": "gemini",
    "generic_tts_http_python": "generic_http",
    "openai_tts2_python": "openai",
    "mistral_tts_python": "mistral",
    "humeai_tts_python": "hume",
    "google_tts_python": "google",
    "cosy_tts_python": "cosy",
    "breeze_tts_python": "breeze",
    "typecast_tts_python": "typecast",
    "yoob_tts_python": "yoob",
}


@contextmanager
def install_hook(extension_name, config, monkeypatch):
    module = import_module(f".{HOOKS[extension_name]}", __package__)
    reference = Reference()
    with monkeypatch.context() as scoped:
        installed = module.Hook().install(scoped, reference, config)
        yield installed if installed is not None else reference
