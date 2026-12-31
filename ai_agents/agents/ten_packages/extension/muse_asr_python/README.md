# muse_asr_python

Streaming speech-to-text for TEN Framework, backed by Meta Muse Voice
Transcribe (`muse-voice-transcribe-1.0`) over its realtime WebSocket API, with
the model's own turn detection.
Vendor docs: <https://dev.meta.ai/docs/speech-to-text> and
<https://dev.meta.ai/docs/api-reference/voice/realtime>.

## Features

- Interim and final transcripts. The session runs in `ENDPOINTING` mode with
  cumulative partials: each `transcript` event is the text of the open turn so
  far, and each `speechComplete` is that turn's final, punctuated text. A turn
  gives exactly one final.
- Timestamps from the vendor's own audio position (`audioProcessedMs` of
  `speechStart` and `speechComplete`), mapped onto the user's audio: silence
  the extension sent is left out, and audio dropped during an outage is
  counted.
- `asr_finalize`: the vendor decides where a turn ends and has no request to
  end one, so a finalize sends the audio held for the next batch at once and
  completes when every turn open at that moment has its final. With no turn
  open it completes at once. `asr_finalize_end` also follows
  `finalize_timeout_ms`, a disconnect, or stop.
- Time to last word (`ttlw`): when a turn is still open at a finalize, it is
  the time from the finalize to that turn's final, as for other vendors. When
  the vendor had already ended the turn and sent its final, there was nothing
  left to wait for and `ttlw` is reported as 0; a finalize with no new final
  since the previous one reports none.
- Keeps the stream alive: the vendor closes a stream that stops sending
  audio, so after 0.5 s without audio the extension sends silence at real-time
  pace until audio returns.
- Language bias by name or code (`en-US` becomes `English`), or automatic
  detection across the 25 supported languages, with code-switching.
- Keywords from `hotwords` and `params.keywords`.
- Reconnects with exponential backoff; audio received during an outage is kept
  and sent first when the connection returns.
- Stop sends the last audio, then `endStream`, and waits briefly for the
  vendor's last results.
- Connection state, errors, metrics and feature reports through the standard
  ASR interface.

## Configuration

| Property | Default | Meaning |
| --- | --- | --- |
| `params.api_key` | `${env:MUSE_API_KEY\|}` | Required. Sent only in the first WebSocket frame as `authorization.accessToken: "Bearer <key>"`; a `Bearer ` prefix given with the key is not doubled |
| `params.model` | `muse-voice-transcribe-1.0` | The only realtime transcription model |
| `params.language_bias` | absent | A list of languages to bias towards, by name (`"Mandarin Chinese"`) or code (`"zh-CN"`); at most 25 |
| `params.language` | absent | One language, by name or code, or `auto`. Used when `params.language_bias` is absent |
| `language` | `""` | Used only when both of the above are absent. A language the model cannot take means auto-detect, with a warning |
| `params.keywords`, `hotwords` | none | Merged and de-duplicated; at most 1000 of at most 200 characters. Weights such as `term\|10` are stripped |
| `params.url` | Meta's endpoint | `wss://` (`ws://` only to localhost). A redirect is never followed |
| `finalize_timeout_ms` | 2000 | How long a finalize waits for the final of an open turn. The vendor took up to 1.4 s after the end of speech to end a turn in testing |
| `reconnect_delay_ms` | 500 | First reconnect delay; it doubles per attempt, up to 4 s |
| `reconnect_max_attempts` | 0 | Failed reconnects in a row before a fatal error; 0 retries for ever |
| `dump`, `dump_path` | off | Write the audio sent to the vendor (not the silence) to `muse_asr_in.pcm` |

Supported languages: Arabic, Bengali, Dutch, English, French, German, Hebrew,
Hindi, Indonesian, Italian, Japanese, Kannada, Korean, Malay, Mandarin Chinese,
Marathi, Polish, Portuguese, Spanish, Tagalog, Tamil, Telugu, Thai, Turkish,
Vietnamese. The vendor accepts an unknown language name without an error and
ignores it, so the extension refuses one at start instead.

Results report the language as BCP-47 when exactly one language is biased (the
caller's own regional code when given, otherwise the usual one, e.g. `en-US`);
with auto-detect or several languages the language is left empty.

The extension always sends `mode=ENDPOINTING`, `audioEncoding=PCM_16KHZ`,
`partialMode=CUMULATIVE` and `emitAudioProgress=false`; values given for these
are dropped with a warning. Other params are added to the handshake unchecked,
with a warning naming the key. The vendor ignores fields it does not know.

## Errors

- A configuration the vendor cannot serve (unknown model, unsupported
  language, a missing key or a malformed URL) is a fatal error at start, before
  any connection.
- An upgrade refused with 400, 401, 402, 403 or 404 is fatal and never
  retried. So are vendor errors of type `authentication_error`,
  `permission_error` or `invalid_request_error`, the codes `invalid_api_key`,
  `billing_not_configured` and `model_not_found`, and close code 1008 (an
  invalid request, or a stream that broke the vendor's pacing rules).
- Close codes 1011 (a server error, or the one-hour session limit) and 1013
  (rate limited), and network failures, are non-fatal and retried with
  backoff, for ever by default or up to `reconnect_max_attempts` in a row; the
  count restarts after every successful handshake.
- A completed normal close that the vendor starts reconnects without an error.
  Three sessions in a row that close within 1 s of opening are fatal.
- API keys and bearer tokens are removed from every error and log message.

## Limits

- Audio must be sent at about real time: the vendor refuses audio more than
  5 s ahead of what it has processed. The outage buffer therefore keeps at
  most 2 s, dropping the oldest audio first.
- A session lasts at most one hour by default; the extension then reconnects.
  Turn ids restart with every session.
- A word cut by a disconnect may be lost, and audio queued for a socket that
  dies is not resent.
- Timings are turn-level only: the vendor reports no word timings or
  confidence.
- The vendor allows 256 concurrent streams per team.

## Tests

```bash
task test-extension EXTENSION=agents/ten_packages/extension/muse_asr_python
```

The tests run against a local mock of the realtime service
(`tests/mock_server.py`) and never reach the real service.

The ASR guarder runs against the real service with the configs in
`tests/configs` and needs `MUSE_API_KEY`:

```bash
task asr-guarder-test EXTENSION=muse_asr_python
```
