"""Test bootstrap for Spero ASR extension.

The TEN runtime packages (``ten_ai_base``, ``ten_runtime``) ship inside the
``ten_agent_build`` image, not on PyPI, so local runs get a minimal stand-in.
In CI both packages import normally and the stand-in is never installed.
"""

from __future__ import annotations

import asyncio
import enum
import sys
import types
from pathlib import Path

EXT_PARENT = Path(__file__).resolve().parents[2]
if str(EXT_PARENT) not in sys.path:
    sys.path.insert(0, str(EXT_PARENT))


def _install_stub() -> None:
    try:
        import ten_ai_base  # noqa: F401
        import ten_runtime  # noqa: F401

        return
    except ImportError:
        pass

    base = types.ModuleType("ten_ai_base")
    base.__path__ = []  # type: ignore[attr-defined]

    const = types.ModuleType("ten_ai_base.const")
    const.LOG_CATEGORY_KEY_POINT = "key_point"  # type: ignore[attr-defined]
    const.LOG_CATEGORY_TRANSCRIPTS = "transcripts"  # type: ignore[attr-defined]
    const.LOG_CATEGORY_VENDOR = "vendor"  # type: ignore[attr-defined]

    pydantic = __import__("pydantic")

    asr = types.ModuleType("ten_ai_base.asr")

    class ASRBufferConfig:
        pass

    class ASRBufferConfigModeKeep(ASRBufferConfig):
        def __init__(self, byte_limit: int = 0) -> None:
            self.byte_limit = byte_limit

    class ASRResult(pydantic.BaseModel):  # type: ignore[misc]
        id: str = ""
        text: str = ""
        final: bool = False
        start_ms: int = 0
        duration_ms: int = 0
        language: str = ""
        words: list = []
        metadata: dict = {}

    class AsyncASRBaseExtension:
        def __init__(self, name: str) -> None:
            self.name = name
            self.ten_env = None
            self.audio_timeline = AudioTimeline()
            self.buffered_frames: asyncio.Queue = asyncio.Queue()
            self.buffered_frames_size = 0
            self.metadata = None
            self.session_id = None

        async def on_init(self, ten_env) -> None:
            self.ten_env = ten_env

        async def on_deinit(self, _ten_env) -> None:
            return None

    asr.ASRBufferConfig = ASRBufferConfig  # type: ignore[attr-defined]
    asr.ASRBufferConfigModeKeep = (  # type: ignore[attr-defined]
        ASRBufferConfigModeKeep
    )
    asr.ASRResult = ASRResult  # type: ignore[attr-defined]
    asr.AsyncASRBaseExtension = (  # type: ignore[attr-defined]
        AsyncASRBaseExtension
    )

    dumper = types.ModuleType("ten_ai_base.dumper")

    class Dumper:
        def __init__(self, path: str) -> None:
            self.path = path
            self._file = None

        async def start(self) -> None:
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
            self._file = open(self.path, "wb")

        async def push_bytes(self, data: bytes) -> None:
            if self._file is not None:
                self._file.write(data)

        async def stop(self) -> None:
            if self._file is not None:
                self._file.close()
                self._file = None

    dumper.Dumper = Dumper  # type: ignore[attr-defined]

    message = types.ModuleType("ten_ai_base.message")

    class ModuleErrorCode(enum.Enum):
        FATAL_ERROR = -1000
        NON_FATAL_ERROR = 1000

    class ModuleError(pydantic.BaseModel):  # type: ignore[misc]
        module: str = ""
        code: int = 0
        message: str = ""

    class ModuleErrorVendorInfo(pydantic.BaseModel):  # type: ignore[misc]
        vendor: str = ""
        code: str = ""
        message: str = ""

    message.ModuleErrorCode = ModuleErrorCode  # type: ignore[attr-defined]
    message.ModuleError = ModuleError  # type: ignore[attr-defined]
    message.ModuleErrorVendorInfo = (  # type: ignore[attr-defined]
        ModuleErrorVendorInfo
    )

    timeline = types.ModuleType("ten_ai_base.timeline")

    class AudioTimeline:
        def __init__(self) -> None:
            self._total_ms = 0

        def add_user_audio(self, duration_ms: int) -> None:
            self._total_ms += duration_ms

        def get_audio_duration_before_time(self, timestamp_ms: int) -> int:
            return timestamp_ms

        def get_total_user_audio_duration(self) -> int:
            return self._total_ms

        def reset(self) -> None:
            self._total_ms = 0

    timeline.AudioTimeline = AudioTimeline  # type: ignore[attr-defined]

    utils = types.ModuleType("ten_ai_base.utils")
    utils.encrypt = (  # type: ignore[attr-defined]
        lambda value: "***" if value else ""
    )

    base.const = const  # type: ignore[attr-defined]
    base.asr = asr  # type: ignore[attr-defined]
    base.dumper = dumper  # type: ignore[attr-defined]
    base.message = message  # type: ignore[attr-defined]
    base.timeline = timeline  # type: ignore[attr-defined]
    base.utils = utils  # type: ignore[attr-defined]

    sys.modules["ten_ai_base"] = base
    sys.modules["ten_ai_base.const"] = const
    sys.modules["ten_ai_base.asr"] = asr
    sys.modules["ten_ai_base.dumper"] = dumper
    sys.modules["ten_ai_base.message"] = message
    sys.modules["ten_ai_base.timeline"] = timeline
    sys.modules["ten_ai_base.utils"] = utils

    runtime = types.ModuleType("ten_runtime")
    runtime.Addon = object  # type: ignore[attr-defined]
    runtime.TenEnv = object  # type: ignore[attr-defined]
    runtime.AsyncTenEnv = object  # type: ignore[attr-defined]
    runtime.AudioFrame = object  # type: ignore[attr-defined]
    runtime.register_addon_as_extension = (  # type: ignore[attr-defined]
        lambda _name: (lambda cls: cls)
    )
    sys.modules["ten_runtime"] = runtime


_install_stub()
