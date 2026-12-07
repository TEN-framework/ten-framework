DUMP_FILE_NAME = "aliyun_asr_bigmodel_in.pcm"
MODULE_NAME_ASR = "asr"

# DashScope error codes that a reconnect with the same account cannot fix.
FATAL_VENDOR_ERROR_CODES = frozenset(
    {
        # Authentication
        "InvalidApiKey",
        # Billing: the account is in arrears.
        "Arrearage",
        # Permission: the account has not activated or bought the model.
        "AccessDenied",
        "AccessDenied.Unpurchased",
    }
)
FATAL_HTTP_STATUS_CODES = frozenset({401, 403})
