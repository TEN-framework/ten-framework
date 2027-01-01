# anam_avatar_python

Streams the agent's speech to an [Anam](https://anam.ai) avatar, which joins
the Agora channel and publishes video of itself speaking it.

## Features

- Two-step session setup: a session token from the API key
  (`POST {anam_base_url}/auth/session-token`), then a streaming session
  (`POST /engine/session`) whose websocket address carries its own auth.
- 24 kHz PCM16 audio, resampled from `input_audio_sample_rate` when needed.
- One `segment_id` per utterance on every `voice` frame and on the
  `voice_end` that closes it, so Anam can tell a new utterance from more of
  the one it is playing.
- `voice_end` is sent after the utterance's last audio frame, never ahead of
  audio still queued.
- On interrupt: `voice_end` naming the cancelled segment, then
  `voice_interrupt`. Audio after that opens a new segment.
- Heartbeat every 5 s; reconnects, and creates a new session after repeated
  failures.

## Frames sent to Anam

| Command | Fields |
| --- | --- |
| `init` | `event_id`, `session_id`, `avatar_id`, `quality`, `version` (`"1.0"`), `video_encoding`, `activity_idle_timeout`, `agora_settings` |
| `voice` | `audio` (base64), `sample_rate`, `encoding` (`PCM16`), `event_id`, `segment_id` |
| `voice_end` | `event_id`, `segment_id` (absent on an interrupt with no utterance open) |
| `voice_interrupt` | `event_id` |
| `heartbeat` | `event_id`, `timestamp` |

## API

Refer to `api` definition in [manifest.json](manifest.json) and default values
in [property.json](property.json). `tts_audio_end` with `reason` 1 marks the
end of an utterance; `flush` interrupts.

## Development

### Unit test

```bash
task test-extension EXTENSION=agents/ten_packages/extension/anam_avatar_python
```
