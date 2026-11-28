#!/usr/bin/env python3
#
# This file is part of TEN Framework, an open source project.
# Licensed under the Apache License, Version 2.0.
# See the LICENSE file for more information.
#

from pathlib import Path

import pytest

from .asr_guarder_profile import get_asr_guarder_profile


def test_default_profile_preserves_existing_guarder_inputs() -> None:
    profile = get_asr_guarder_profile("unconfigured_asr_extension")

    assert profile.config_file == "property_en.json"
    assert profile.expected_language == "en-US"
    assert profile.audio_file == "16k_en_us.pcm"
    assert profile.supports_multi_language is True


def test_yating_profile_routes_to_taiwanese_config(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("YATING_ASR_GUARDER_AUDIO_FILE", raising=False)

    profile = get_asr_guarder_profile("yating_asr_python")

    assert profile.config_file == "property_zh_tw.json"
    assert profile.expected_language == "zh-TW"
    assert profile.supports_multi_language is False
    with pytest.raises(RuntimeError, match="Taiwanese speech"):
        profile.resolve_audio_file("unused")


def test_yating_profile_accepts_explicit_pcm_before_live_test(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    audio_file = tmp_path / "taiwanese_news.pcm"
    audio_file.write_bytes(b"\x00\x00\x01\x00")
    monkeypatch.setenv("YATING_ASR_GUARDER_AUDIO_FILE", str(audio_file))

    profile = get_asr_guarder_profile("yating_asr_python")

    assert profile.resolve_audio_file("unused") == str(audio_file)


def test_yating_profile_rejects_wav_container(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    audio_file = tmp_path / "taiwanese_news.wav"
    audio_file.write_bytes(b"RIFF")
    monkeypatch.setenv("YATING_ASR_GUARDER_AUDIO_FILE", str(audio_file))

    profile = get_asr_guarder_profile("yating_asr_python")

    with pytest.raises(ValueError, match="headerless .pcm"):
        profile.resolve_audio_file("unused")
