#
# This file is part of TEN Framework, an open source project.
# Licensed under the Apache License, Version 2.0.
# See the LICENSE file for more information.
#
from ten_runtime import Addon, TenEnv, register_addon_as_extension

from .extension import ShisaTTSExtension


@register_addon_as_extension("shisa_tts_python")
class ShisaTTSExtensionAddon(Addon):
    def on_create_instance(self, ten_env: TenEnv, name: str, context) -> None:
        ten_env.log_info("ShisaTTSExtensionAddon on_create_instance")
        ten_env.on_create_instance_done(ShisaTTSExtension(name), context)
