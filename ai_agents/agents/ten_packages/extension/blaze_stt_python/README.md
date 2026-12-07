# blaze_stt_python

Streaming speech-to-text for TEN Framework, backed by the
[Blaze](https://blaze.vn) realtime transcription API
(`wss://api.blaze.vn/v1/audio/transcriptions/realtime`).

## Features

- Interim and final transcripts. Each `transcript.text.partial` replaces the
  previous interim; each `transcript.text.done` is reported as final, with the
  utterance's start and duration on the user's audio timeline.
- `asr_finalize` becomes an `input_audio.commit`, sent straight after the last
  audio frame received before it. `asr_finalize_end` follows the next
  `transcript.text.done` (after its final result, if it has text), a
  disconnect, stop, or `finalize_timeout_ms` with no progress from Blaze;
  each interim result restarts that timeout.
- Session options (`topic`, `context`, `keywords`, `languages`,
  `strict_language`, `diarize`, `turn_detection`, `translation`) are sent in
  one `session.update` as the first frame of every connection.
- With `diarize`, the speaker of each final is reported in
  `metadata.asr_info.speaker`.
- Reconnects with exponential backoff; audio received during an outage is kept
  and sent as soon as the connection returns.
- Connection state, errors, metrics and feature reports through the standard
  ASR interface.

## Configuration

| Property | Default | Meaning |
| --- | --- | --- |
| `params.api_key` | `${env:BLAZE_API_KEY\|}` | Required. Sent as `Authorization: Bearer <key>`, never in the URL |
| `params.model` | `blaze-stt-1.5-realtime` | The realtime model |
| `params.language` | absent | `vi`, `en`, `th`, `id`, `ms`, `tl`, `ja`, or `auto` to let Blaze detect it. Regional tags such as `vi-VN` are reduced to the code. Any other value is a fatal error |
| `language` | `""` | Used only when `params.language` is absent. A language Blaze cannot take means Blaze detects it, with a warning. With neither set, `vi` |
| `params.languages` | none | Candidate languages for code-switching, a list or a comma-separated string |
| `params.strict_language` | vendor default | Keep the transcript in the configured language |
| `params.keywords`, `hotwords` | none | Terms to recognise, a list or a comma-separated string; merged and de-duplicated, and a `\|weight` suffix on a hotword is dropped |
| `params.topic`, `params.context` | none | Free text that describes the conversation |
| `params.diarize` | vendor default | Label speakers |
| `params.turn_detection` | vendor default | `{"type": "auto" \| "manual", ...}`; other fields are passed through |
| `params.url`, `params.base_url` | Blaze cloud | A full `ws(s)://` endpoint, or an origin the realtime path is appended to. Credentials and queries are refused |
| `params.headers` | none | Extra upgrade headers; `Authorization` cannot be overridden |
| `finalize_timeout_ms` | 1500 | How long a finalize waits for `transcript.text.done` after Blaze's latest result |
| `reconnect_delay_ms` | 500 | First reconnect delay; it doubles per attempt, up to 8 s |
| `reconnect_max_attempts` | 0 | Failed reconnects in a row before a fatal error; 0 retries for ever |
| `dump`, `dump_path` | off | Write the audio sent to Blaze to `blaze_stt_in.pcm` |

Other keys under `params` are passed to Blaze in `session.update` unchanged,
except `vendor`, which is a host selector. Audio must be 16 kHz mono PCM16;
`params.sample_rate` can only be `16000`.

The reported `asr_result.language` is the BCP-47 tag of the configured
language (`vi-VN`, `en-US`, ...), or empty with `auto`, because Blaze does not
report the language it detected.

## Errors

- A configuration Blaze would refuse (no key, an unsupported language, another
  sample rate, a bad `turn_detection` type, a malformed URL) is a fatal error at
  start, before any connection.
- An upgrade refused with 400, 401, 402, 403 or 404 is fatal and never retried.
  So are `authentication_error`, `permission_error` and
  `insufficient_credits_error`, a refused `session.update`, and a 1008 close.
- Other Blaze `error` events are non-fatal and the session continues.
- A socket that upgrades but sends no `session.created` within 10 s is closed
  as a non-fatal error and reconnects.
- A close that is not a completed closing handshake is a non-fatal error and
  reconnects; a normal close reconnects without an error. Network failures are
  retried with backoff, for ever by default or up to `reconnect_max_attempts` in
  a row; the count restarts after every `session.created`.
- The API key is removed from every error and log message.

## Limits

- Blaze reports utterance times only: `words` is always empty, and interim
  results carry an estimated start.
- An outage longer than the 10 s keep buffer drops the oldest audio.
- A finalize that arrives while disconnected, or after a fatal error, ends at
  once, without a final.
- Blaze accepts an unknown language at connect time and then fails every
  utterance, which is why the language is checked locally.

## Tests

```bash
task test-extension EXTENSION=agents/ten_packages/extension/blaze_stt_python
```

The tests run against a local mock of the Blaze endpoint
(`tests/mock_server.py`) and never reach the real service.

The ASR guarder runs against the real service with the configs in
`tests/configs` and needs `BLAZE_API_KEY`:

```bash
task asr-guarder-test EXTENSION=blaze_stt_python
```
