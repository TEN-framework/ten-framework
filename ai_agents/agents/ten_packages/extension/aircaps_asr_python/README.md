# aircaps_asr_python

Streaming speech-to-text for TEN Framework, backed by AirCaps AI Live-1
(`aircaps-live-1`), a low-latency realtime model with end-of-turn detection.
Vendor docs: <https://aircaps.ai/docs/guides/live-1.md>.

## Features

- Interim and final transcripts. The extension asks for incremental text
  (`transcript_text: "incremental"`), rebuilds the session transcript from each
  `text_delete`/`text_append`, and reports the part after the last final as
  the current turn. Punctuation the vendor settles onto a turn that was already
  reported final is not repeated at the start of the next one.
- `asr_finalize` becomes a Live-1 `finalize`, sent straight after the last
  audio frame received before it. `asr_finalize_end` follows the final that
  answers it, or `finalize_timeout_ms`, a disconnect, or stop. A final that
  ends a turn on its own (`end_of_turn: true`) does not answer a finalize.
- The session address is looked up before every connection
  (`GET /v1/realtime/endpoint?model=aircaps-live-1`), as the vendor requires.
  If the lookup fails with a server or network error, the last address that
  worked is used, then the vendor's documented default.
- Language pinning or auto-detection with mid-sentence switching; with `auto`,
  each final reports the language most of its tokens were in.
- Key terms, smart formatting, background suppression and the vendor's
  end-of-turn settings. With `end_of_turn` on, each final carries `end_of_turn`,
  `reason` and `end_of_turn_confidence` in `metadata.asr_info`.
- Reconnects with exponential backoff; audio received during an outage is kept
  and sent first when the connection returns, ahead of any finalize.
- Connection state, errors, metrics and feature reports through the standard
  ASR interface.

## Configuration

| Property | Default | Meaning |
| --- | --- | --- |
| `params.api_key` | `${env:AIRCAPS_API_KEY\|}` | Required. Sent as `Authorization: Bearer <key>` on the lookup and the session, never in the URL |
| `params.model` | `aircaps-live-1` | The only realtime model |
| `params.language` | absent | `en`, `es`, `fr`, `de`, `pt`, `hi`, `ja`, `ko`, `zh` (a region such as `en-US` is reduced to `en`), or `auto`. An explicit empty value means auto-detect |
| `language` | `""` | Used only when `params.language` is absent. A code the model cannot take means auto-detect, with a warning |
| `params.keyterms`, `hotwords` | none | Merged and de-duplicated; at most 60 of at most 100 characters. Weights such as `term\|10` are stripped |
| `params.smart_format` | vendor default | Formats numbers, dates and the like. English only |
| `params.background_suppression` | vendor default | Suppresses background speech |
| `params.end_of_turn` | vendor default | Vendor end-of-turn detection |
| `params.end_of_turn_mode` | vendor default | `min_latency`, `balanced` or `max_accuracy` |
| `params.end_of_turn_threshold` | vendor default | 0.2 to 0.9 |
| `params.min_turn_silence_ms` | vendor default | 0 to 1000 |
| `params.max_turn_silence_ms` | vendor default | 0, or 500 to 5000 |
| `params.vad_threshold` | vendor default | 0.3 to 0.9 |
| `params.lookup_url` | AirCaps cloud | The address lookup, `https://` (`http://` only to localhost) |
| `params.url` | looked up | A fixed session address that skips the lookup: `wss://` (`ws://` only to localhost). A redirect is never followed |
| `finalize_timeout_ms` | 1000 | How long a finalize waits for its final |
| `reconnect_delay_ms` | 500 | First reconnect delay; it doubles per attempt, up to 4 s |
| `reconnect_max_attempts` | 0 | Failed reconnects in a row before a fatal error; 0 retries for ever |
| `dump`, `dump_path` | off | Write the audio sent to the vendor to `aircaps_asr_in.pcm` |

Flags may be given as booleans or as strings (`"true"`, `"false"`); the vendor
accepts only JSON booleans, so they are converted.

The extension always sends `encoding=pcm_s16le`, `sample_rate=16000`,
`channels=1`, `transcript_text=incremental` and `client=ten-framework`; values
given for these are dropped with a warning. Other params are passed to the
vendor unchecked, with a warning naming the key; the vendor refuses unknown
fields.

## Errors

- A configuration the vendor always refuses (unknown model, unsupported
  language, `smart_format` outside English, a turn setting out of range, a
  missing key or a malformed URL) is a fatal error at start, before any
  connection.
- A lookup or upgrade refused with 400, 401, 402, 403 or 404 is fatal and never
  retried. So are the vendor errors `unauthorized`, `account_disabled`,
  `unsupported_model`, `invalid_start`, `invalid_message`,
  `insufficient_balance`, `audio_before_ready` and `invalid_audio_frame`, and
  the close codes 4400 and 4401.
- `quota_unavailable` (another session is open on the account),
  `streaming_unavailable`, `internal_error`, server restarts and network
  failures are non-fatal and retried with backoff, for ever by default or up to
  `reconnect_max_attempts` in a row; the count restarts after every successful
  handshake.
- A completed normal close (for example at the one-hour session limit)
  reconnects without an error. Three sessions in a row that close within 1 s of
  opening are fatal.
- API keys and bearer tokens are removed from every error and log message.

## Limits

- One concurrent session per vendor account by default; a second is refused
  with `quota_unavailable` until the first closes.
- Audio must be sent at real-time pace: the vendor ends a session that receives
  more than about 2 s in a burst (`realtime_rate_exceeded`). The outage buffer
  therefore keeps at most 1.5 s, dropping the oldest audio first; later
  timestamps shift earlier by what was dropped.
- A session lasts at most one hour; the extension then reconnects.
- A word cut by a disconnect may be lost or duplicated, and audio queued for a
  socket that dies is not resent.
- A finalize that arrives while disconnected sends nothing; it ends at its
  deadline or at the next final. After a fatal error it ends at once.
- `token_languages` is used only to pick the reported language; word timings
  are not reported.

## Tests

```bash
task test-extension EXTENSION=agents/ten_packages/extension/aircaps_asr_python
```

The tests run against a local mock of the lookup and the session
(`tests/mock_server.py`) and never reach the real service.

The ASR guarder runs against the real service with the configs in
`tests/configs` and needs `AIRCAPS_API_KEY`:

```bash
task asr-guarder-test EXTENSION=aircaps_asr_python
```
