# shisa_asr_python

TEN speech-to-text extension for
[Shisa AI realtime ASR](https://docs.shisa.ai/en/asr/realtime), which is tuned
for Japanese and also handles English and Chinese.

The extension keeps one WebSocket to `wss://api.shisa.ai/ws/asr/realtime`,
streams 16 kHz PCM16 as `input_audio.append` messages, and publishes
`asr.partial_result` / `asr.final_result` as TEN `asr_result` data.

## Configuration

```json
{
  "dump": false,
  "dump_path": "/tmp",
  "params": {
    "api_key": "${env:SHISA_API_KEY}",
    "language": "ja"
  }
}
```

| Parameter | Default | Description |
| --- | --- | --- |
| `params.api_key` | required | Full Shisa key, including the `shsk:` prefix. |
| `params.language` | `ja` | `ja`, `en`, `zh` or `auto`. Locale forms such as `en-US` are accepted. |
| `params.default_language` | not sent | Fallback when `language` is `auto` and detection is not confident. |
| `params.language_detection_mode` | `session` | `session` or `utterance`, used with `auto`. |
| `params.hotwords` | `[]` | Up to 50 terms that bias final results. |
| `params.hotwords_by_language` | not sent | Terms keyed by language (`ja`, `en`, `zh`). |
| `params.finalize_timeout_ms` | `8000` | Upper bound for one `asr_finalize`. |
| `params.finalize_grace_ms` | `800` | How long voiced audio may go unreported before finalize treats it as noise. |
| `params.voiced_rms_threshold` | `300` | PCM16 RMS above which a frame counts as voiced. |
| `params.url` | Shisa endpoint | Alternative endpoint. Credentials, queries and fragments are rejected. |
| `dump` / `dump_path` | `false` / `/tmp` | Write the raw input audio to `shisa_asr_in.pcm`. |

Results use the locales `ja-JP`, `en-US` and `zh-CN`.

## How finalize works

Shisa has no finalize or commit message. Its VAD ends an utterance
(`speech_stopped`), and the `asr.final_result` follows. On `asr_finalize` the
extension:

1. Sends any buffered audio.
2. Keeps the vendor stream moving. Live audio is used while it flows; when the
   input is idle, the extension sends 100 ms of silence every 100 ms. Silence is
   never written to the dump, and timestamps exclude it.
3. Sends `asr_finalize_end` once every utterance the server opened has its
   final, and no locally voiced audio is left unreported. If nothing was
   pending, it answers immediately; otherwise it gives up at
   `finalize_timeout_ms`.

`asr_finalize_end` always echoes the request's own `finalize_id` and metadata,
including when the extension is disconnected or the wait times out.

## Connection handling

- The extension reports `connected` only after `session.created`. One 10 s
  deadline covers the TCP/TLS connection, the upgrade and the session
  handshake.
- HTTP `401`/`403`, other client errors and invalid-config rejections are
  fatal and are not retried.
- Capacity (`429`, `503`), network failures and abnormal closes are non-fatal
  and retried with exponential backoff (0.5 s doubling to 30 s), without limit.
- A normal close sends no error but still reconnects.
- Audio is buffered while disconnected (up to 10 MB) and sent in order after
  reconnecting. Buffered audio from an older TEN session is dropped.
- Each result carries the TEN session that sent its audio, even when it
  arrives after a newer session's frames.

## Tests

```bash
task test-extension EXTENSION=agents/ten_packages/extension/shisa_asr_python
```

```bash
task asr-guarder-test EXTENSION=shisa_asr_python CONFIG_DIR=tests/configs
```
