# Yating ASR Python extension

Streams PCM audio from TEN Framework to Yating's real-time ASR service and
emits the standard TEN `asr_result`, `asr_finalize_end`, `metrics`, `error`,
and connection-status messages.

## Configuration

The default and acceptance target is Taiwanese news audio. Set
`YATING_ASR_API_KEY` only for an explicitly approved live run. The configured
vendor pipeline is `asr-zh-tw-std`, Yating's documented Mandarin/Taiwanese
mixed-speech model:

| Pipeline | TEN result language | Description |
| --- | --- | --- |
| `asr-zh-tw-std` | `zh-TW` | **Default; Taiwanese acceptance target** |
| `asr-zh-en-std` | `zh-CN` | Mandarin with English mixing |
| `asr-en-std` | `en-US` | English |
| `asr-jp-std` | `ja-JP` | Japanese |

The extension accepts signed 16-bit little-endian PCM, mono, at 16 kHz. It
does not resample input.

Important properties:

| Property | Default | Purpose |
| --- | --- | --- |
| `url` | `wss://asr.api.yating.tw/ws/v1/` | WebSocket endpoint |
| `params.token_url` | `https://asr.api.yating.tw/v1/token` | One-time-token endpoint |
| `params.pipeline` | `asr-zh-tw-std` | Yating Mandarin/Taiwanese pipeline |
| `params.language` | `zh-TW` | TEN result label; not sent to Yating |
| `params.s3_cus_model_key` | empty | Optional custom language-model key |
| `params.chunk_size_bytes` | `2000` | Required Yating binary audio chunk size |
| `params.finalize_timeout_ms` | `15000` | Final-result/EOF wait bound |
| `params.max_reconnect_attempts` | `0` | Transient retry limit; `0` means unlimited |
| `params.audio_buffer_byte_limit` | `10485760` | Disconnected-audio memory cap |

`language` is TEN metadata. Yating selects recognition behavior from
`pipeline`; the token request contains `pipeline` and, only when configured,
`options.s3CusModelKey`. Yating currently has no hotword or boosting API.
`s3_cus_model_key` selects a pre-existing custom language model and must not be
treated as hotword support.

Each connection performs exactly one token request and consumes that token for
one WebSocket. Tokens are neither cached nor reused. A TEN `asr_finalize`
flushes the final partial audio chunk, sends the zero-length binary EOF used by
Yating's official SDK, waits for `asr_eof` and any non-empty result's final
transcript, closes the old socket, and emits `asr_finalize_end`. A confirmed EOF
with no non-empty result completes a silent turn without waiting for a
transcript. The next audio frame lazily creates a new connection with a fresh
token; finalize alone does not consume an unused token. A bounded timeout
prevents callers from hanging, but the extension does not invent a final
transcript when the vendor returns none.

## Tests

The extension-local suite replaces both token HTTP and WebSocket transports.
It never reads `YATING_ASR_API_KEY` and makes no request to Yating:

```bash
./tests/bin/start
```

The runner removes `YATING_ASR_API_KEY` and every live-test opt-in variable from
its environment, then sets `YATING_ASR_TEST_MODE=offline`. The seven
compatibility areas use Taiwanese configuration and mock transcripts: result
mapping, dump, finalize, invalid parameters, metrics, reconnect, and vendor
errors. Seven offline preflight cases protect the opt-in live-service test:
they validate the 16 kHz mono PCM16 WAV before reading a credential, normalize
Taiwanese acceptance keywords, and keep missing-key errors free of credential
paths. The live test itself is skipped unless explicitly enabled and limits the
run to one token request with reconnect disabled.

The shared ASR guarder has a Yating-specific profile. It selects
`property_zh_tw.json`, requires a caller-supplied Taiwanese headerless PCM file,
expects `zh-TW`, and skips the unsupported multi-language case. Audio validation
happens before the extension starts, so a missing file, WAV container, empty
file, or odd PCM byte count cannot consume a token:

```bash
export YATING_ASR_API_KEY=...
export YATING_ASR_GUARDER_AUDIO_FILE=/absolute/path/to/16k_zh_tw_news.pcm
task asr-guarder-test EXTENSION=yating_asr_python -- \
  -k test_connection_status
```

Run guarder cases one at a time and only with an approved live-service budget.
Each connection and each post-finalize turn needs a new one-time token. The
extension-local suite remains the default regression command because it cannot
read live credentials or open a Yating connection.
