# blaze_tts_python

Streaming text-to-speech for TEN Framework, backed by the
[Blaze](https://blaze.vn) realtime speech API
(`wss://api.blaze.vn/v1/audio/speech/realtime`).

## Features

- One WebSocket, opened at start and kept across requests. Text is sent with
  `input_text.append` as it arrives; Blaze speaks each complete sentence at
  once (`mode=stream`), and `text_input_end` sends `input_text.flush` for the
  rest.
- Raw PCM16 mono at the configured sample rate, with `tts_audio_start`, one
  `tts_audio_end` per request and a TTFB metric measured from the first text
  sent to the first audio received.
- Whitespace-only chunks are held and sent with the text that follows them. A
  request with no text ends at once, without reaching Blaze.
- A flush interrupts the request in progress. Blaze has no cancel message, so
  if text was already sent the socket is closed and a fresh one opened; its
  queued speech never reaches the graph.
- Connection state, errors, metrics, per-request dumps and feature reports
  through the standard TTS interface.

## Configuration

| Property | Default | Meaning |
| --- | --- | --- |
| `params.api_key` | `${env:BLAZE_API_KEY\|}` | Required. Sent as `Authorization: Bearer <key>`, never in the URL |
| `params.model` | `blaze-tts-2-realtime` | A realtime model, such as `blaze-tts-1.5-realtime`, `blaze-tts-2.5-realtime` or `blaze-tts-3-realtime` |
| `params.voice` | `HN-Nam-2-BL` | A Blaze voice for the model and language |
| `params.language` | `vi` | The language code; regional tags such as `vi-VN` are reduced to the code |
| `params.sample_rate` | 24000 | 8000, 16000, 22050, 24000, 44100 or 48000 |
| `params.speed` | vendor default | 0.5 to 2.0 |
| `params.url`, `params.base_url`, `url` | Blaze cloud | A full `ws(s)://` endpoint, or (`base_url`) an origin the realtime path is appended to, in that order of precedence. Credentials and queries are refused |
| `headers`, `params.headers` | none | Extra upgrade headers, `params.headers` winning; `Authorization` cannot be overridden |
| `response_timeout_ms` | 10000 | How long a flushed request waits for Blaze's next audio or `speech.done` |
| `reconnect_delay_ms` | 500 | First reconnect delay; it doubles per attempt, up to 8 s |
| `dump`, `dump_path` | off | Write each request's audio to `blaze_tts_<request_id>.pcm` |

The extension always asks for `response_format=pcm` and `mode=stream`. Other
keys under `params` are passed to Blaze as query parameters unchanged, except
`vendor`, which is a host selector.

## Errors

- A configuration that cannot work (no key, an unsupported sample rate or
  format, a speed out of range, a malformed URL) is a fatal error at start,
  before any connection.
- An upgrade refused with 400, 401, 402, 403 or 404, an
  `authentication_error`, `permission_error` or `insufficient_credits_error`,
  or a session Blaze refuses (an unknown model or language) is fatal and never
  retried. Later requests end with an error reason without repeating it.
- Any other Blaze `error` during a request ends that request with an error and
  replaces the socket. Other connect failures are non-fatal and retried with
  backoff for as long as the extension runs.
- A close during a request ends it with a non-fatal error and reconnects; a
  normal close between requests reconnects without an error.
- The API key is removed from every error and log message.

## Limits

- Blaze sends no word timings, so no `tts_text_result` is produced.
- An unknown voice, or a voice that does not match the model, is accepted at
  connect time and fails each request with a non-fatal error.
- Interrupting a request that has text in flight costs one reconnect.

## Tests

```bash
task test-extension EXTENSION=agents/ten_packages/extension/blaze_tts_python
```

The tests run against a local mock of the Blaze endpoint
(`tests/mock_server.py`) and never reach the real service.

The TTS guarder runs against the real service with the configs in
`tests/configs` and needs `BLAZE_API_KEY`:

```bash
task tts-guarder-test EXTENSION=blaze_tts_python
```
