# Yoob TTS Extension

A TEN Framework extension for expressive text-to-speech with [Yoob](https://yoob.com).
Audio streams over HTTP as 48 kHz, 16-bit mono PCM while it is rendered.

## Features

- Streaming synthesis: audio frames go out as soon as the first chunk is rendered
- Built-in and cloned voices (`GET /v1/voices`)
- Inline tags such as `[laughing]` or `[whisper] ... [/whisper]` are performed, not read out
- Free-text delivery `instructions`, `speed`, and a `seed` for repeatable renders
- `quality`: `best` (default) or `fast` for a quicker first sound
- Interruption (flush) stops the stream at once
- PCM dump for debugging

## Configuration

```json
{
  "dump": false,
  "dump_path": "./",
  "params": {
    "api_key": "${env:YOOB_API_KEY}",
    "base_url": "https://tts-api.yoob.com/v1",
    "model": "yoob-tts-1",
    "voice": "w1243",
    "quality": "best"
  }
}
```

## Key Properties

- `params.api_key`: Yoob API key (from [app.yoob.com](https://app.yoob.com/signup))
- `params.voice`: a voice id from `GET /v1/voices`, built-in or cloned
- `params.model`: `yoob-tts-1`
- `params.quality`: `best` (default) or `fast`
- `params.instructions`: free-text delivery, for example `"warm voice, softly spoken"`
- `params.speed`: 0.5 to 2.0
- `params.seed`: makes renders repeatable
- `params.base_url`: API base URL (default `https://tts-api.yoob.com/v1`)

Any other field in `params` is passed to the API as is. See the [API reference](https://app.yoob.com/public/docs/api-reference).

## Running Tests

```bash
cd yoob_tts_python
tman -y install --standalone
./tests/bin/start
```

TTS guarder (real API). The output rate is always 48 kHz, so the sample-rate comparison is off:

```bash
ENABLE_SAMPLE_RATE=False task tts-guarder-test EXTENSION=yoob_tts_python
```

## Environment Variables

- `YOOB_API_KEY` - Your Yoob API key
