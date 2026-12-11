# reson8_asr_python

Streaming speech-to-text for TEN Framework, backed by the
[Reson8](https://reson8.dev) realtime API
(`wss://api.reson8.dev/v1/speech-to-text/realtime`).

## Features

- Interim and final transcripts; each interim replaces the previous one, and
  only a vendor final is reported as final.
- `asr_finalize` becomes a Reson8 `flush_request`, sent straight after the last
  audio frame received before it. `asr_finalize_end` follows the matching
  `flush_confirmation`, or `finalize_timeout_ms`, a disconnect, or stop.
- Language pinning, language lists and per-utterance auto-detection.
- Vocabulary biasing with phrases, custom models and patterns.
- Reconnects with exponential backoff; audio received during an outage is kept
  and sent first when the connection returns.
- Connection state, errors, metrics and feature reports through the standard
  ASR interface.

## Configuration

| Property | Default | Meaning |
| --- | --- | --- |
| `params.api_key` | `${env:RESON8_API_KEY\|}` | Required. Sent as `Authorization: ApiKey <key>`, never in the URL |
| `params.model` | `rumble-2` | `rumble-2` or `resonant-1` |
| `params.language` | absent | A code (`en`, `en-US`), a list (`nl,en`) or `auto`. An explicit empty value means auto-detect |
| `language` | `""` | Used only when `params.language` is absent. A code the model cannot take means auto-detect, with a warning |
| `params.phrases`, `hotwords` | none | Merged, de-duplicated, at most 250; weights such as `term\|10` are stripped |
| `params.custom_model_id` | none | A custom model created with the Reson8 API |
| `params.bias_strength` | vendor default (0.45) | 0 to 1 |
| `params.patterns` | none | `resonant-1` only, and not with phrases or a custom model |
| `params.filler_mode` | vendor default | `clean`, `natural` or `verbatim` |
| `params.number_format` | vendor default | `digits` or `words`, `rumble-2` only |
| `params.include_words`, `params.include_confidence` | vendor default | Word timings and confidence |
| `params.url`, `params.headers` | Reson8 cloud | A `wss://` URL (`ws://` only to localhost), for a proxy or a self-hosted deployment. A redirect is never followed. `Authorization` cannot be overridden |
| `finalize_timeout_ms` | 1000 | How long a finalize waits for its confirmation |
| `reconnect_delay_ms` | 500 | First reconnect delay; it doubles per attempt, up to 4 s |
| `reconnect_max_attempts` | 0 | Failed reconnects in a row before a fatal error; 0 retries for ever |
| `dump`, `dump_path` | off | Write the audio sent to the vendor to `reson8_asr_in.pcm` |

Language codes are reduced to the vendor's short form (`en-US` to `en`,
`zh-HK`/`zh-TW` to `yue`, `no` to `nb`, `tl` to `fil`) and checked against the
model's language list.

The extension always sends `encoding=pcm_s16le`, `sample_rate=16000`,
`channels=1`, `include_interim`, `include_timestamps` and `include_language`;
values given for these are dropped with a warning, because a wrong one fails
silently on the vendor side. `diarize` and `max_speakers` are dropped. Other
scalar params are passed to the vendor unchecked, with a warning naming the key.

## Errors

- A configuration the vendor always refuses (unknown model, unsupported
  language, `bias_strength` above 1, patterns with phrases, a missing key or a
  malformed URL) is a fatal error at start, before any connection.
- An upgrade refused with 400, 401, 402, 403 or 404 is fatal and never retried;
  the vendor's `X-Error-Message` is the reason.
- 429 and network failures are non-fatal and retried with backoff, for ever by
  default or up to `reconnect_max_attempts` in a row; the count restarts after
  every successful handshake.
- A close after opening (1011, 1006, 4000) is a non-fatal error and reconnects.
  A completed normal close (1000 or 1001) reconnects without an error. Three
  sessions in a row that close within 1 s of opening are fatal: the vendor
  accepts some invalid settings and then closes at once.
- API keys, header values and URL queries are removed from every error and log
  message.

## Limits

- The free Reson8 plan allows one connection at a time; a second is refused
  with 429 until the first closes.
- A word cut by a disconnect may be lost or duplicated, and audio queued for a
  socket that dies is not resent.
- An outage longer than the 10 MB keep buffer (about 5 minutes) drops the oldest
  audio, and later timestamps shift earlier by that amount.
- A finalize that arrives while disconnected sends no flush; it ends at its
  deadline or at the next final. After a fatal error it ends at once.
- The self-hosted deployment supports neither phrases nor custom models, and
  still needs a non-empty `api_key`.
- The `turns` endpoint, diarization and browser tokens are not supported.

## Tests

```bash
task test-extension EXTENSION=agents/ten_packages/extension/reson8_asr_python
```

The tests run against a local mock of the Reson8 endpoint
(`tests/mock_server.py`) and never reach the real service.

The ASR guarder runs against the real service with the configs in
`tests/configs` and needs `RESON8_API_KEY`:

```bash
task asr-guarder-test EXTENSION=reson8_asr_python
```
