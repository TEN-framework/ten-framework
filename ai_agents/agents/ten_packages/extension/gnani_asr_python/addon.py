from ten_runtime import Addon, TenEnv, register_addon_as_extension


@register_addon_as_extension("gnani_asr_python")
class GnaniASRExtensionAddon(Addon):
    def on_create_instance(self, ten_env: TenEnv, name: str, context) -> None:
        from .extension import GnaniASRExtension

        ten_env.on_create_instance_done(GnaniASRExtension(name), context)
