#
# This file is part of TEN Framework, an open source project.
# Licensed under the Apache License, Version 2.0.
# See the LICENSE file for more information.
#
from ten_runtime import (
    Addon,
    TenEnv,
    register_addon_as_extension,
)

from .extension import SperoASRExtension


@register_addon_as_extension("spero_asr_python")
class SperoASRExtensionAddon(Addon):
    """Addon class for registering the Spero ASR extension."""

    def on_create_instance(
        self, ten_env: TenEnv, addon_name: str, context
    ) -> None:
        ten_env.log_info(f"Creating Spero ASR extension instance: {addon_name}")
        ten_env.on_create_instance_done(SperoASRExtension(addon_name), context)
