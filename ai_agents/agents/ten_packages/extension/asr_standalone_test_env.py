"""Shared ten_env mocks for ASR extension standalone unit tests."""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, MagicMock


def configure_mock_ten_env_for_asr_on_init(
    ten_env: Any,
    *,
    auto_connect: bool = False,
    dump_path: str | None = None,
) -> Any:
    """Attach AsyncMocks for property reads performed by AsyncASRBaseExtension.on_init."""
    ten_env.get_property_bool = AsyncMock(return_value=(auto_connect, None))
    if dump_path is None:
        ten_env.get_property_string = AsyncMock(return_value=("", object()))
    else:
        ten_env.get_property_string = AsyncMock(return_value=(dump_path, None))
    return ten_env


def magic_mock_ten_env_for_asr_on_init(
    *,
    auto_connect: bool = False,
    dump_path: str | None = None,
) -> MagicMock:
    env = MagicMock()
    configure_mock_ten_env_for_asr_on_init(
        env, auto_connect=auto_connect, dump_path=dump_path
    )
    return env
