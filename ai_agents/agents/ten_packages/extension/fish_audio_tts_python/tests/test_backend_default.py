#
# This file is part of TEN Framework, an open source project.
# Licensed under the Apache License, Version 2.0.
# See the LICENSE file for more information.
#
"""Tests for the Fish Audio model (backend) default and override."""

from fish_audio_tts_python.config import FishAudioTTSConfig


def test_backend_defaults_to_s3_pro_without_property_json():
    config = FishAudioTTSConfig(api_key="test-key")
    config.update_params()

    assert config.backend == "s3-pro"


def test_explicit_backend_overrides_the_default():
    config = FishAudioTTSConfig(
        api_key="test-key", params={"backend": "s2-pro"}
    )
    config.update_params()

    assert config.backend == "s2-pro"
    assert "backend" not in config.params
