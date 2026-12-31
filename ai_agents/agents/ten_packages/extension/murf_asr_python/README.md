# Murf realtime ASR

This extension streams PCM16 mono audio to Murf Finch over the persistent
Speech to Text WebSocket. It sends an `AudioConfig` message, paces 20 ms binary
frames, maps Murf `partial` and `final` events to TEN `asr_result`, sends
`Finalize` for `asr_finalize`, and uses `KeepAlive` while the call is idle.

Set `MURF_API_KEY` in the environment. Finch Indic uses the India endpoint and
`finch_indic_1.0` by default. Finch Global uses
`wss://us-east.api.murf.ai/v1/transcription/stream-input` with
`finch_global_1.0`.

Provider reference: [Murf Speech to Text streaming](https://murf.ai/api/docs/speech-to-text/streaming).
