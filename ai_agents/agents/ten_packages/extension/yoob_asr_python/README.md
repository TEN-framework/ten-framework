# Yoob ASR Extension

A TEN Framework extension for streaming speech-to-text with [Yoob](https://yoob.com)
over its realtime WebSocket API.

## Features

- Real-time transcription over one WebSocket session per connection (up to an hour of audio)
- Two models: `yoob-asr-turbo-v1` (fastest, 25 languages) and `yoob-asr-pro-v1` (most accurate, 47 languages)
- Partial and final transcripts, with word timings on every final
- Explicit finalize: the current utterance's final arrives at once, and the session stays open for the next turn
- Optional vocabulary list to favor names and jargon (`yoob-asr-turbo-v1`)
- Bounded reconnects with backoff; invalid keys and unsupported languages are reported as fatal
- Audio dump for debugging

## Configuration

```json
{
  "dump": false,
  "dump_path": "/tmp",
  "finalize_timeout_ms": 2000,
  "params": {
    "api_key": "${env:YOOB_API_KEY}",
    "base_url": "wss://tts-api.yoob.com/v1/audio/transcriptions/stream",
    "model": "yoob-asr-turbo-v1",
    "language": "en",
    "sample_rate": 16000,
    "interim_results": true
  }
}
```

## Key Properties

- `params.api_key`: Yoob API key (from [app.yoob.com](https://app.yoob.com/signup))
- `params.model`: `yoob-asr-turbo-v1` (default) or `yoob-asr-pro-v1`
- `params.language`: language code such as `en`, `de` or `es` (`en-US` style codes work too)
- `params.sample_rate`: input sample rate; the API takes 16000 Hz, 16-bit mono PCM
- `params.interim_results`: emit partial transcripts (default `true`)
- `params.vocabulary`: optional comma-separated words or phrases to favor (`yoob-asr-turbo-v1`)
- `params.accuracy`: optional; `standard` turns off the extra accuracy pass on English finals
- `finalize_timeout_ms`: how long a finalize waits for the final of open speech
- `dump`, `dump_path`: PCM dump of the audio sent

Supported languages per model: [API reference](https://app.yoob.com/public/docs/api-reference).

## Running Tests

```bash
cd yoob_asr_python
tman -y install --standalone
./tests/bin/start
```

ASR guarder (real API):

```bash
task asr-guarder-test EXTENSION=yoob_asr_python
```

## Environment Variables

- `YOOB_API_KEY` - Your Yoob API key
