# NyoLab ASR Extension

Streaming speech-to-text for Philippine languages (Filipino, Hiligaynon and
more) through the [NyoLab](https://nyolab.ai) speech API.

- One WebSocket per session to `<base_url>/v1/asr`, carrying 16-bit PCM up and
  interim/final results down.
- Server-side endpointing sends a final after a pause, so graphs that never
  send `asr_finalize` still get finals. `asr_finalize` is also supported.
- Reconnects with backoff, and replays the buffered audio after a reconnect.
- Built on `AsyncASRBaseExtension` (`ten_ai_base` 0.7).

## Requirements

Set these environment variables in `ai_agents/.env`:

```bash
NYO_API_KEY=<your NyoLab API key>
NYO_BASE_URL=wss://api.nyolab.ai
```

## Configuration

All settings go in the `params` object.

| Property | Type | Default | Description |
|---|---|---|---|
| `api_key` | string | `${env:NYO_API_KEY}` | NyoLab API key, sent as a Bearer header. Required. |
| `base_url` | string | `${env:NYO_BASE_URL}` | Gateway URL. The extension appends `/v1/asr`. Required. |
| `model` | string | `""` | An ASR model ID from `GET /v1/models`. Empty uses the default Filipino model. |
| `language` | string | `""` | `fil`, `hil`, `en` and other codes; BCP-47 tags such as `fil-PH` also work. Empty follows the model. |
| `sample_rate` | int | `16000` | 8000, 16000, 24000, 44100 or 48000. |
| `interim_results` | bool | `true` | Send interim results. |
| `endpointing_ms` | int | `1000` | Silence that ends an utterance. `0` turns it off, so finals come only from `asr_finalize`. |
| `buffer_ms` | int | `2000` | Audio kept to replay after a reconnect. |
| `reconnect_window_ms` | int | `120000` | How long one outage may last before a fatal error. |
| `allow_insecure` | bool | `false` | Allow `ws://` to a non-local host. |
| `tls_verify` | bool | `true` | Verify the `wss://` certificate. |

Top-level properties: `finalize_timeout_ms` (default `3500`), `dump` (default
`false`) and `dump_path` (default `/tmp`). With `dump` on, the audio sent
upstream is written to `nyo_asr_in.pcm`.

### Models

The gateway's `GET /v1/models` lists the models it serves. At the time of
writing:

| Model | Description |
|---|---|
| `halohalo/asr-fil` | Filipino, the default |
| `fw/whisper-large-v3-pld-fil-norm` | Filipino, larger and slower |
| `fw/whisper-large-v3-pld-hil-norm` | Hiligaynon |

The extension checks the configured model against this list when it starts.

## Graph Example

```json
{
  "type": "extension",
  "name": "stt",
  "addon": "nyolab_asr_python",
  "extension_group": "stt",
  "property": {
    "params": {
      "api_key": "${env:NYO_API_KEY}",
      "base_url": "${env:NYO_BASE_URL}",
      "model": "halohalo/asr-fil",
      "language": "fil"
    }
  }
}
```

Add `{"path": "../../../ten_packages/extension/nyolab_asr_python"}` to the app's
`manifest.json`.

## Errors

- A missing key, a rejected key (HTTP 401/403), a TLS failure, an unknown model
  or an outage longer than `reconnect_window_ms` sends one FATAL `asr_error`.
  After that the extension stops and does not reconnect.
- Shorter outages and retryable server errors are NON_FATAL. The extension
  keeps buffering audio and reconnects.
- `vendor_info.vendor` is `nyo`.

## Metrics

TTFW and TTLW are reported through vendor metrics. The server's values are used
when it sends them, otherwise the extension measures them itself.

## Tests

The unit tests use an in-process fake server and need no API key:

```bash
cd ai_agents
task test-extension EXTENSION=agents/ten_packages/extension/nyolab_asr_python
```

The guarder runs against the live API with `NYO_API_KEY` set:

```bash
task asr-guarder-test EXTENSION=nyolab_asr_python CONFIG_DIR=tests/configs
```
