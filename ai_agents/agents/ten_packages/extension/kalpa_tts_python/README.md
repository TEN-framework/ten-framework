# kalpa_tts_python

Text-to-speech from [Kalpa](https://kalpalabs.ai) for TEN voice agents, over
Kalpa's streaming WebSocket
([`WSS /v1/tts/{voice_id}/stream`](https://docs.kalpalabs.ai/reference#wss-v1-tts-voice-id-stream)).
The default model, `kalpa-tts-1`, speaks English, Hindi and code-switched
Hinglish.

## Configuration

Create an API key at <https://kalpalabs.ai/dashboard/keys/> and set
`KALPA_TTS_API_KEY` in `ai_agents/.env`. Only `params.api_key` is required.

```json
{
  "params": {
    "api_key": "${env:KALPA_TTS_API_KEY|}",
    "voice_id": "18c26f49-9f9c-400c-bec9-7467f28e1db5",
    "model": "kalpa-tts-1",
    "sample_rate": 24000
  }
}
```

| Property | Default | Meaning |
|---|---|---|
| `params.api_key` | required | Kalpa API key. |
| `params.voice_id` | Arjun | A voice id from `GET /v1/voices`. A voice is offered for some models only; `GET /v1/voices?model=kalpa-tts-1` lists that model's voices. |
| `params.model` | `kalpa-tts-1` | A model id from `GET /v1/models`. |
| `params.sample_rate` | `24000` | Output rate in Hz: `8000`, `16000`, `22050`, `24000`, `32000`, `44100` or `48000`. Audio is 16-bit mono PCM. |
| `params.chunk_length_schedule` | Kalpa's default, `[50, 80, 120, 150]` | Characters Kalpa buffers before each successive part of a request starts generating: 1 to 10 values from 50 to 2000. Lower values start audio earlier with less prosodic context. |
| `params.base_url` | `wss://api.kalpalabs.ai` | Host of another Kalpa deployment. |
| `sentence_spacing` | `true` | Add a space after sentence punctuation so speech can start before the next piece arrives. Set to `false` to preserve split names such as `example.` + `com` or `file.` + `txt`. |
| `dump`, `dump_path` | `false`, `/tmp` | Write each request's audio to `kalpa_dump_<request_id>.pcm`. |

Generation parameters such as `temperature`, `acoustic_temperature` and
`audio_quality` go in `params`. See the [Kalpa documentation](https://docs.kalpalabs.ai/text-to-speech#generation-parameters).

## Behavior

- **Streaming.** The session opens when the extension starts. Each
  `tts_text_input` is sent as it arrives. A request is one Kalpa
  utterance: Kalpa starts speaking at the first complete sentences and keeps
  the prosody continuous across the request, and `text_input_end` ends it.
  Long requests span up to 20 utterances of at most 8,000 characters each.
- **Interruption.** `tts_flush` sends `cancelResponse` to discard pending
  text and audio. The extension reuses the connection once Kalpa sends
  `cancelled`. If that takes over 500 ms, it opens a new session instead.
  The interrupted request gets `tts_audio_end` with reason `INTERRUPTED`.
- **TTFB** runs from the first text of a request sent to Kalpa until its
  first audio arrives. Connection setup is not part of it.
- **Empty requests.** A request with no text, or only whitespace, ends at
  once with a `tts_audio_end` and no audio.
- **Errors.** Invalid credentials, account restrictions, unknown voices or
  models and invalid session settings are fatal. Dropped connections,
  overload and generation failures end the request with one non-fatal error.
  The extension never replays text. If audio started, it sends
  `tts_audio_end` with reason `ERROR`. It reconnects with backoff for the
  next request and stops after five consecutive connection failures.
- **Timeouts.** After 30 seconds without a response to a flushed utterance
  (`response_timeout`) or activity on unfinished input (`input_timeout`),
  the extension fails that request and opens a new session.
- **Subtitles.** Kalpa does not return word timestamps, so the extension
  sends no `tts_text_result`.

## Tests

The standalone tests run the extension against a local server that speaks
Kalpa's protocol (`tests/mock_server.py`); they need no key.

```bash
task test-extension EXTENSION=agents/ten_packages/extension/kalpa_tts_python
```

The guarder runs against the Kalpa API with `KALPA_TTS_API_KEY` set:

```bash
task tts-guarder-test EXTENSION=kalpa_tts_python CONFIG_DIR=tests/configs
```
