# Spero TTS Extension

A TEN Framework Text-to-Speech extension for Spero's OpenAI-compatible HTTP speech API (`POST https://api.spero.audio/v1/audio/speech`).

See [Spero](https://spero.audio), [Spero Docs](https://spero.audio/docs), and [Spero Text-to-Speech](https://spero.audio/text-to-speech) for full protocol details.

## Features

- Low-latency HTTP streaming (`stream: true`, ~330 ms TTFB, 24 kHz 16-bit signed LE mono PCM)
- Public voices: `spero-f1` (female, US English, default) and `spero-m1` (male, US English)
- Model: `spero-v1` ($20.00 / 1M characters)
- Automatic paragraph/sentence chunking when streaming inputs exceed 600 characters
- File mode (`stream: false`) supporting `speed` (`0.9`–`1.1`) and `sample_rate` (`8000`/`16000`/`24000`)
- Optional Zero Data Retention (`X-Data-Retention: zero`)
- TTFB metrics and optional PCM dump files

## Configuration

```json
{
  "dump": false,
  "dump_path": "/tmp",
  "params": {
    "api_key": "${env:SPERO_API_KEY|}",
    "base_url": "https://api.spero.audio/v1",
    "model": "spero-v1",
    "voice": "spero-f1",
    "response_format": "pcm",
    "stream": true,
    "zero_data_retention": false
  }
}
```

### Properties

- `params.api_key`: Spero API key sent as `Authorization: Bearer <key>`
- `params.base_url`: Spero API base URL (default `https://api.spero.audio/v1`)
- `params.url`: Direct speech endpoint URL override (takes precedence over `base_url`)
- `params.model`: `spero-v1` (default)
- `params.voice`: `spero-f1` (default) or `spero-m1`
- `params.response_format`: `pcm` (default) or `wav` when `stream: true`; `mp3`/`wav`/`flac`/`opus`/`pcm`/`ulaw` when `stream: false`
- `params.stream`: `true` (default) for chunked 24 kHz PCM16 streaming (`speed`/`sample_rate` omitted) or `false` for file synthesis
- `params.speed`: `0.9`–`1.1` (file mode `stream: false` only)
- `params.sample_rate`: `8000`, `16000`, or `24000` (file mode `stream: false` only)
- `params.zero_data_retention`: send `X-Data-Retention: zero` header when `true`
- `dump`: enable PCM output dump
- `dump_path`: directory or path for PCM dumps

## Running Tests

```bash
cd spero_tts_python
tman -y install --standalone
./tests/bin/start
```

## Environment Variables

- `SPERO_API_KEY` - Your Spero API key
