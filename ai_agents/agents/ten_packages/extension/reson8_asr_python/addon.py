from ten_runtime import Addon, TenEnv, register_addon_as_extension

from .extension import Reson8ASRExtension


@register_addon_as_extension("reson8_asr_python")
class Reson8ASRExtensionAddon(Addon):
    def on_create_instance(self, ten_env: TenEnv, name: str, context) -> None:
        ten_env.log_info("on_create_instance")
        ten_env.on_create_instance_done(Reson8ASRExtension(name), context)
