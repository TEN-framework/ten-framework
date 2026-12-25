# Gnani realtime ASR

This extension streams PCM16 mono audio to Gnani Prisma over
`wss://api.vachana.ai/stt/v3/stream`. It buffers incoming TEN audio and sends
exactly 1,024-byte frames at the configured sample rate, then maps Gnani
transcript events to TEN `asr_result` messages.

Provider reference: [Gnani realtime STT](https://docs.gnani.ai/api/STT/stt-websocket).

Set `GNANI_API_KEY` in the environment. The default model is `prisma-v3.0`,
with `en-IN` and 16 kHz audio. Use `language_code: "indic-auto"` for automatic
language detection. Gnani accepts 8, 16, 44.1 and 48 kHz PCM16 mono input.

The connection is opened during extension startup. A dropped connection is
reopened with bounded exponential backoff. `asr_finalize` sends Gnani's
`commit` control frame and waits for the final transcript before emitting
`asr_finalize_end`.
