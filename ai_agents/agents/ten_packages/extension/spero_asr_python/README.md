# Spero ASR Extension

A TEN Framework extension that provides real-time Speech-to-Text (STT / ASR) using Spero's streaming WebSocket API (`wss://api.spero.audio/v1/audio/stream`).

See [Spero](https://spero.audio), [Spero Docs](https://spero.audio/docs), and [Spero Speech-to-Text](https://spero.audio/speech-to-text) for full protocol details.

## Features

- Real-time streaming STT over WebSocket (`Authorization: Bearer <SPERO_API_KEY>`)
- Raw 16 kHz mono signed 16-bit LE PCM (`int16`) input
- Models: `odesa-1-pro` ($0.09/hr), `odesa-1-fast` ($0.054/hr), `odesa-1-mini` ($0.036/hr)
- Supports `en` + 36 ISO language codes and `auto` language detection
- Partial and final transcript events with turn latency metadata
- Explicit finalize via `{"type": "flush"}` and graceful close via `{"type": "stop"}`
- Optional Zero Data Retention (`X-Data-Retention: zero`)
- Bounded exponential-backoff reconnection (stops immediately on fatal auth/billing/validation close codes `4400`/`4401`/`4402`)
- Optional PCM audio dumping for debugging

## Configuration

```json
{
  "dump": false,
  "dump_path": "/tmp",
  "finalize_timeout_ms": 2000,
  "params": {
    "api_key": "${env:SPERO_API_KEY|}",
    "base_url": "wss://api.spero.audio/v1/audio/stream",
    "model": "odesa-1-pro",
    "language": "en",
    "smart_format": true,
    "transcription_mode": "verbatim",
    "vad_silence_ms": 600,
    "partial_ms": 320,
    "vad_rms": 0.012,
    "max_turn_s": 16.0,
    "sample_rate": 16000,
    "zero_data_retention": false
  }
}
```

### Properties

- `params.api_key`: Spero API key (sent via `Authorization: Bearer` header, never in the URL query string)
- `params.base_url`: Streaming WebSocket endpoint (default `wss://api.spero.audio/v1/audio/stream`)
- `params.model`: `odesa-1-pro` (default), `odesa-1-fast`, or `odesa-1-mini`
- `params.language`: `en` (default), ISO language code, or `auto`
- `params.smart_format`: `true` or `false`
- `params.transcription_mode`: `verbatim` (default), `clean`, or `verbatim_latin`
- `params.vad_silence_ms`: integer `200`–`3000` (default `600`)
- `params.partial_ms`: integer `150`–`2000` (default `320`)
- `params.vad_rms`: float `0.001`–`0.2` (default `0.012`)
- `params.max_turn_s`: float `3.0`–`30.0` (default `16.0`)
- `params.sample_rate`: `16000` (16 kHz mono PCM16 LE)
- `params.zero_data_retention`: send `X-Data-Retention: zero` header when `true`
- `dump`: enable PCM input dump output
- `dump_path`: directory for PCM dumps
- `finalize_timeout_ms`: max wait for `final` after `flush`

## Running Tests

```bash
cd spero_asr_python
tman -y install --standalone
./tests/bin/start
```

## Environment Variables

- `SPERO_API_KEY` - Your Spero API key
