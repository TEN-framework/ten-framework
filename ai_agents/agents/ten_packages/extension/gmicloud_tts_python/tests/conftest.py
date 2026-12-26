"""TEN runtime test doubles for unit tests outside a TEN app."""

from __future__ import annotations

import enum
import importlib.util
import sys
import types
from pathlib import Path

from pydantic import BaseModel


class _Addon:
    pass


class _TenEnv:
    def log_info(self, *_args, **_kwargs) -> None:
        pass


class _AsyncTenEnv:
    def log_debug(self, *_args, **_kwargs) -> None:
        pass

    def log_error(self, *_args, **_kwargs) -> None:
        pass


def _register_addon_as_extension(_name):
    def decorator(cls):
        return cls

    return decorator


ten_runtime = types.ModuleType("ten_runtime")
ten_runtime.Addon = _Addon
ten_runtime.TenEnv = _TenEnv
ten_runtime.AsyncTenEnv = _AsyncTenEnv
ten_runtime.register_addon_as_extension = _register_addon_as_extension
sys.modules.setdefault("ten_runtime", ten_runtime)

ten_ai_base = types.ModuleType("ten_ai_base")
ten_ai_base.__path__ = []
utils = types.ModuleType("ten_ai_base.utils")
utils.encrypt = lambda value: "***"
ten_ai_base.utils = utils
const = types.ModuleType("ten_ai_base.const")
const.LOG_CATEGORY_VENDOR = "vendor"
struct = types.ModuleType("ten_ai_base.struct")


class TTS2HttpResponseEventType(enum.Enum):
    RESPONSE = "response"
    END = "end"
    FLUSH = "flush"
    ERROR = "error"
    INVALID_KEY_ERROR = "invalid_key_error"


struct.TTS2HttpResponseEventType = TTS2HttpResponseEventType
tts2_http = types.ModuleType("ten_ai_base.tts2_http")


class AsyncTTS2HttpConfig(BaseModel):
    pass


class AsyncTTS2HttpClient:
    pass


class AsyncTTS2HttpExtension:
    def __init__(self, name: str) -> None:
        self.name = name


tts2_http.AsyncTTS2HttpConfig = AsyncTTS2HttpConfig
tts2_http.AsyncTTS2HttpClient = AsyncTTS2HttpClient
tts2_http.AsyncTTS2HttpExtension = AsyncTTS2HttpExtension
sys.modules.setdefault("ten_ai_base", ten_ai_base)
sys.modules.setdefault("ten_ai_base.utils", utils)
sys.modules.setdefault("ten_ai_base.const", const)
sys.modules.setdefault("ten_ai_base.struct", struct)
sys.modules.setdefault("ten_ai_base.tts2_http", tts2_http)

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location(
    "gmicloud_tts_python",
    ROOT / "__init__.py",
    submodule_search_locations=[str(ROOT)],
)
assert spec is not None and spec.loader is not None
package = importlib.util.module_from_spec(spec)
sys.modules["gmicloud_tts_python"] = package
spec.loader.exec_module(package)

# The local folder name is not the TEN package name. Keep pytest package
# setup from importing the extension root __init__.py as a top-level module.
sys.modules.setdefault("__init__", types.ModuleType("__init__"))
