#
# This file is part of TEN Framework, an open source project.
# Licensed under the Apache License, Version 2.0.
# See the LICENSE file for more information.
#
from ten_runtime import Addon, register_addon_as_extension, TenEnv


@register_addon_as_extension("sofyasearch_tool_python")
class SofyaSearchToolExtensionAddon(Addon):

    def on_create_instance(self, ten_env: TenEnv, name: str, context) -> None:
        from .extension import SofyaSearchToolExtension

        ten_env.on_create_instance_done(SofyaSearchToolExtension(name), context)
