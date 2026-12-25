# Gnani realtime TTS

This extension uses Gnani Timbre's realtime WebSocket at
`wss://api.vachana.ai/api/v1/tts`. Text chunks are buffered until
`text_input_end`, then sent over one persistent connection. Base64 audio chunks
are decoded and emitted as signed PCM16 mono frames, followed by the TEN
`tts_audio_end` event after Gnani's `complete` message.

Provider reference: [Gnani realtime TTS](https://docs.gnani.ai/api/TTS/tts-websocket).

Set `GNANI_API_KEY` in the environment. The default model is `timbre-v3.0`,
voice `Shivani`, language `en-IN`, and 24 kHz raw PCM output. Supported output
rates are 8, 16, 22.05, 24, 44.1 and 48 kHz. This adapter intentionally uses
`container: raw` and `encoding: pcm_s16le` so WAV headers never reach TEN's PCM
audio contract.

The extension connects during startup, reconnects lazily after a dropped
connection, measures TTFB from the provider text send to the first non-empty
audio chunk, and keeps per-request PCM dumps isolated when `dump` is enabled.
Gnani does not expose word timestamps in this realtime response, so subtitle
alignment is not emitted.
