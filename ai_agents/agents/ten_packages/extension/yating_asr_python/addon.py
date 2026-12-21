from ten_runtime import Addon, TenEnv, register_addon_as_extension

from .extension import YatingASRExtension


@register_addon_as_extension("yating_asr_python")
class YatingASRExtensionAddon(Addon):
    def on_create_instance(self, ten: TenEnv, addon_name: str, context) -> None:
        ten.log_info("on_create_instance")
        ten.on_create_instance_done(YatingASRExtension(addon_name), context)
