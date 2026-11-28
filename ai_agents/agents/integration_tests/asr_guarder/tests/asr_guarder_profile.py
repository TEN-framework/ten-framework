#!/usr/bin/env python3
#
# This file is part of TEN Framework, an open source project.
# Licensed under the Apache License, Version 2.0.
# See the LICENSE file for more information.
#

import os
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class AsrGuarderProfile:
    """Provider-specific inputs and capabilities used by ASR guarder tests."""

    config_file: str
    expected_language: str
    audio_file: str | None
    supports_multi_language: bool = True
    audio_override_env: str | None = None

    def resolve_config_file(self, config_dir: str) -> str:
        config_path = Path(config_dir) / self.config_file
        if not config_path.is_file():
            raise FileNotFoundError(f"Config file not found: {config_path}")
        return str(config_path)

    def resolve_audio_file(self, test_data_dir: str) -> str:
        audio_path: Path | None = None

        if self.audio_override_env:
            override = os.environ.get(self.audio_override_env)
            if override:
                audio_path = Path(override).expanduser()

        if audio_path is None and self.audio_file:
            audio_path = Path(test_data_dir) / self.audio_file

        if audio_path is None:
            raise RuntimeError(
                "No test audio is configured. Set "
                f"{self.audio_override_env} to a headerless 16 kHz, mono, "
                "signed 16-bit little-endian PCM file containing Taiwanese "
                "speech. This check runs before the extension starts or "
                "requests a vendor token."
            )

        if audio_path.suffix.lower() != ".pcm":
            raise ValueError(
                f"ASR guarder audio must be a headerless .pcm file, got: {audio_path}"
            )
        if not audio_path.is_file():
            raise FileNotFoundError(f"Audio file not found: {audio_path}")

        file_size = audio_path.stat().st_size
        if file_size == 0 or file_size % 2 != 0:
            raise ValueError(
                "ASR guarder audio must contain non-empty signed 16-bit PCM "
                f"samples, got {file_size} bytes: {audio_path}"
            )

        return str(audio_path)


_DEFAULT_PROFILE = AsrGuarderProfile(
    config_file="property_en.json",
    expected_language="en-US",
    audio_file="16k_en_us.pcm",
)

_EXTENSION_PROFILES = {
    "yating_asr_python": AsrGuarderProfile(
        config_file="property_zh_tw.json",
        expected_language="zh-TW",
        audio_file=None,
        supports_multi_language=False,
        audio_override_env="YATING_ASR_GUARDER_AUDIO_FILE",
    ),
}


def get_asr_guarder_profile(extension_name: str) -> AsrGuarderProfile:
    return _EXTENSION_PROFILES.get(extension_name, _DEFAULT_PROFILE)
