#
# This file is part of TEN Framework, an open source project.
# Licensed under the Apache License, Version 2.0.
# See the LICENSE file for more information.
#
"""Addon registration for the GMI Cloud TEN TTS extension."""

from ten_runtime import Addon, TenEnv, register_addon_as_extension


@register_addon_as_extension("gmicloud_tts_python")
class GmicloudTTSExtensionAddon(Addon):
    """Register gmicloud_tts_python with the TEN runtime."""

    def on_create_instance(self, ten_env: TenEnv, name: str, context) -> None:
        """Create one GmicloudTTSExtension instance."""
        from .extension import GmicloudTTSExtension

        ten_env.log_info("gmicloud tts on_create_instance")
        ten_env.on_create_instance_done(GmicloudTTSExtension(name), context)
