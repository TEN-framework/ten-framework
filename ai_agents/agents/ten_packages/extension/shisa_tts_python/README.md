# shisa_tts_python

TEN text-to-speech extension for [Shisa AI TTS](https://docs.shisa.ai/en/tts/),
which produces natural Japanese and English speech.

The extension uses Shisa's
[WebSocket streaming API](https://docs.shisa.ai/en/tts/websocket)
(`wss://api.shisa.ai/ws/tts/realtime`). It opens a session at startup, sends
each text as a `tts.speak` request, and emits the binary PCM16 frames as they
arrive.

## Configuration

```json
{
  "dump": false,
  "dump_path": "/tmp",
  "params": {
    "api_key": "${env:SHISA_API_KEY}",
    "voice_id": "${env:SHISA_TTS_VOICE_ID|61ba1141-60aa-4bc3-a3b3-be1ec20700b3}"
  }
}
```

| Parameter | Default | Description |
| --- | --- | --- |
| `params.api_key` | required | Full Shisa key, including the `shsk:` prefix. Sent as `Authorization: Bearer …` on the WebSocket upgrade. |
| `params.voice_id` | `61ba1141-…` | Voice UUID from `GET https://api.shisa.ai/tts/voices`. The voice must support streaming `pcm`. |
| `params.sample_rate` | `24000` | Output rate. Only voices that list several rates accept an override; the default is never sent. |
| `params.temperature` | not sent | Variation control for Qwen-backed voices. |
| `params.base_url` / `params.url` | `wss://api.shisa.ai` | Alternative endpoint. A top-level `url` wins over `params.url`, which wins over `params.base_url`. |
| `headers` | `{}` | Extra upgrade headers. An explicit `Authorization` header replaces the generated one. |
| `dump` / `dump_path` | `false` / `/tmp` | Write each request's PCM to `shisa_dump_<request_id>.pcm`. |

Other `params` keys are passed through in `session.update`. The extension
always requests `format: "pcm"` with `audio_transport: "binary"`.

## Behaviour

- **Connection:** the session is opened during startup. It reports
  `connected` only after `session.created`, and one 10 s deadline covers the
  connection, the upgrade and the session handshake.
- **One synthesis at a time:** Shisa runs one synthesis per session, so text
  chunks are sent one after another; each completes at `tts.usage`. Text
  longer than 5,000 characters is split at sentence boundaries.
- **Flush:** Shisa has no cancel message, so a flush closes the session to
  drop unread audio. A fresh session opens in the background.
- **Dropped connections:** a closed session is replaced in the background
  with exponential backoff. If it closes before any audio for a text, that
  text is sent once more on the new session.
- **Errors:** HTTP `401`/`403`/`404` on the upgrade, an unknown voice,
  unsupported audio settings and denied access are fatal. Rate limits,
  `backend_unavailable` and `backend_request_failed` are non-fatal and end
  only the current request.
- **Audio:** frames that split a 16-bit sample are re-aligned before they are
  emitted. If Shisa reports a different sample rate from the configured one,
  the extension reports a fatal error instead of playing audio at the wrong
  speed.
- **Subtitles:** word timestamps are not available, because Shisa returns
  audio only.

## Tests

```bash
task test-extension EXTENSION=agents/ten_packages/extension/shisa_tts_python
```

The standalone tests run against a local WebSocket server that implements
Shisa's protocol. The guarder needs a real key with TTS access:

```bash
task tts-guarder-test EXTENSION=shisa_tts_python CONFIG_DIR=tests/configs
```
