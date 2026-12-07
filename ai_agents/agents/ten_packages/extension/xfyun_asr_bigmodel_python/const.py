DUMP_FILE_NAME = "xfyun_asr_bigmodel_in.pcm"
MODULE_NAME_ASR = "asr"
TIMEOUT_CODE = 10105

# Errors that a reconnect with the same account cannot fix.
# Handshake HTTP statuses: 401 missing or invalid key or signature,
# 403 clock skew or IP not in the whitelist.
FATAL_HANDSHAKE_STATUS_CODES = frozenset({401, 403})
# In-band codes: 10005 app_id authorization failed or service not activated,
# 10110 insufficient engine authorization, 10313 app_id missing or not
# matching api_key, 11200 usage over the limit or feature not authorized,
# 11201 daily or purchased usage used up, 11203 authorization expired.
FATAL_VENDOR_ERROR_CODES = frozenset({10005, 10110, 10313, 11200, 11201, 11203})
