from ten_runtime import Addon, TenEnv, register_addon_as_extension

from .extension import MuseASRExtension


@register_addon_as_extension("muse_asr_python")
class MuseASRExtensionAddon(Addon):
    def on_create_instance(self, ten_env: TenEnv, name: str, context) -> None:
        ten_env.log_info("on_create_instance")
        ten_env.on_create_instance_done(MuseASRExtension(name), context)
