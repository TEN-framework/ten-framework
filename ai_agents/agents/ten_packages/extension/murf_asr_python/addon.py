from ten_runtime import Addon, TenEnv, register_addon_as_extension


@register_addon_as_extension("murf_asr_python")
class MurfASRExtensionAddon(Addon):
    def on_create_instance(self, ten_env: TenEnv, name: str, context) -> None:
        from .extension import MurfASRExtension

        ten_env.on_create_instance_done(MurfASRExtension(name), context)
