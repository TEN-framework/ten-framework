# NyoLab TTS Extension

Streaming text-to-speech for Philippine languages (Filipino and Hiligaynon)
through the [NyoLab](https://nyolab.ai) speech API.

- One WebSocket to `<base_url>/v1/tts` carries many requests in turn. Text
  streams up in pieces and PCM audio streams back.
- LLM text that arrives without `text_input_end` is still spoken: a sentence is
  sent after a short pause or once it is long enough.
- Supports flush, `update_configs` (voice, language, model) and optional word
  timestamps for subtitles.
- Built on `AsyncTTS2BaseExtension` (`ten_ai_base` 0.7) in WebSocket mode.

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
| `base_url` | string | `${env:NYO_BASE_URL}` | Gateway URL. The extension appends `/v1/tts`. Required. |
| `model` | string | `halohalo/tts-fil` | A TTS model ID from `GET /v1/models`. |
| `voice` | string | `""` | A speaker ID. Empty uses the model's default speaker. |
| `language` | string | `""` | Empty follows the model. |
| `sample_rate` | int | `24000` | Fallback only. The output rate is the model's own. |
| `request_timeout_ms` | int | `30000` | Inactivity limit for one request. |
| `reconnect_window_ms` | int | `120000` | How long one outage may last before a fatal error. |
| `segment_idle_ms` | int | `1000` | Speak buffered text after this much idle time. `0` turns it off. |
| `segment_max_ms` | int | `6000` | Split long text at the next sentence end after this long. |
| `boundary_hint_ms` | int | `250` | Speak a finished sentence after this short pause. `0` turns it off. |
| `idle_open_end_ms` | int | `0` | End a request that has no `text_input_end` after this much idle time. `0` turns it off. |
| `enable_words` | bool | `false` | Send word timestamps as `tts_text_result`. |
| `allow_insecure` | bool | `false` | Allow `ws://` to a non-local host. |
| `tls_verify` | bool | `true` | Verify the `wss://` certificate. |

Top-level properties: `dump` (default `false`) and `dump_path` (default
`/tmp`). With `dump` on, each request's audio is written to
`nyo_dump_<request_id>.pcm`.

### Models And Voices

| Model | Description |
|---|---|
| `halohalo/tts-fil` | Filipino, 24 kHz, ten speakers: `FIL_0051`, `FIL_0059`, `FIL_0078` (default), `FIL_0079`, `FIL_0081`, `FIL_0084`, `FIL_0107`, `FIL_0113`, `FIL_0115`, `FIL_0135` |
| `halohalo/tts-hil` | Hiligaynon, 16 kHz, one speaker (leave `voice` empty) |

The gateway's `GET /v1/models` is the up-to-date list. An unknown voice or model
is reported as an error.

## Graph Example

```json
{
  "type": "extension",
  "name": "tts",
  "addon": "nyolab_tts_python",
  "extension_group": "tts",
  "property": {
    "params": {
      "api_key": "${env:NYO_API_KEY}",
      "base_url": "${env:NYO_BASE_URL}",
      "model": "halohalo/tts-fil"
    }
  }
}
```

Add `{"path": "../../../ten_packages/extension/nyolab_tts_python"}` to the app's
`manifest.json`.

## Errors

- A rejected key (HTTP 401/403), an unknown voice, a TLS failure or an outage
  longer than `reconnect_window_ms` sends one FATAL `tts_error`, together with
  the request's `tts_audio_end`. After that the extension does not reconnect.
- A busy engine costs only the affected sentence: one NON_FATAL `tts_error` with
  `vendor_info.code` `busy`, and the reply continues.
- `vendor_info.vendor` is `nyo`.

## Metrics

- TTFB: from the first text sent to the first non-empty audio frame. Connection
  time is excluded.
- `request_event_interval_ms`: from `tts_audio_start` to `tts_audio_end`.
- `request_total_audio_duration_ms`: the duration of the PCM sent.

## Tests

The unit tests use an in-process fake server and need no API key:

```bash
cd ai_agents
task test-extension EXTENSION=agents/ten_packages/extension/nyolab_tts_python
```

The guarder runs against the live API with `NYO_API_KEY` set:

```bash
task tts-guarder-test EXTENSION=nyolab_tts_python
```
