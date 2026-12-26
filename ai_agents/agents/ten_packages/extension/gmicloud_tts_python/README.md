# gmicloud_tts_python

`gmicloud_tts_python` is a TEN Framework HTTP TTS extension for GMI Cloud. `GmicloudTTSExtension` extends `AsyncTTS2HttpExtension`. `GmicloudTTSClient` posts to `POST /api/v1/ie/requestqueue/apikey/requests`, resolves synchronous `outcome.audio_url` and `outcome.media_urls` responses, polls queued requests at `GET /api/v1/ie/requestqueue/apikey/requests/{request_id}`, downloads WAV audio without sending the GMI API key to the media host, and yields mono signed 16-bit PCM in 20 ms chunks.

Community-maintained by Jayanng, GMI Cloud Ambassador. This is not an official GMI Cloud or TEN Framework project.

## Models

| Model id | Request fields | Default voice | WAV returned by GMI |
| --- | --- | --- | --- |
| `inworld-tts-2` | `text`, `voice_id`, `audio_encoding`, `speaking_rate`, `temperature`, `timestamp_type` | `Dennis` | 48000 Hz mono |
| `inworld-tts-2-flash` | `text`, `voice_id`, `audio_encoding`, `speaking_rate`, `temperature`, `timestamp_type` | `Dennis` | 48000 Hz mono |
| `minimax-tts-speech-2.8-turbo` | `text`, `voice_id`, `speed`, `format` | `English_expressive_narrator` | 32000 Hz stereo, down-mixed and resampled |
| `minimax-tts-speech-2.8-hd` | `text`, `voice_id`, `speed`, `format` | `English_expressive_narrator` | 32000 Hz stereo, down-mixed and resampled |
| `Chatterbox-tts` | `data`, `voice_uuid`, `output_format` | `params.voice` must contain a Resemble voice UUID | WAV, decoded to configured PCM rate |

Model switching is `params.model`. Voice switching is `params.voice`. Unknown model ids use the Inworld request shape. Live synthesis through this extension verified `inworld-tts-2` with voice `Dennis` and `minimax-tts-speech-2.8-turbo` with voice `English_expressive_narrator`, including MiniMax `format: "wav"` returning WAV audio. The other model ids in the table use the same tested request shapes and were not live-run through this extension. MiniMax queued synthesis can take minutes before first audio. Timestamp fields are requested from Inworld when configured; subtitle alignment events are not emitted.

## Install in a TEN app

Add the extension path to the app `manifest.json` dependency list:

```json
{"path": "../../../ten_packages/extension/gmicloud_tts_python"}
```

Set `GMI_CLOUD_API_KEY` in the app environment. The default `property.json` reads `${env:GMI_CLOUD_API_KEY}`.

## Graph node

```json
{
  "type": "extension",
  "name": "tts",
  "addon": "gmicloud_tts_python",
  "extension_group": "tts",
  "property": {
    "dump": false,
    "params": {
      "api_key": "${env:GMI_CLOUD_API_KEY}",
      "model": "inworld-tts-2",
      "voice": "Dennis",
      "sample_rate": 48000,
      "speed": 1.0
    }
  }
}
```

Wire `llm` text output to `tts`, then wire `tts` audio output to the RTC or playback extension in the graph.

## API

Refer to the `api` definition in [manifest.json](manifest.json) and default values in [property.json](property.json).

| Parameter | Type | Default | Description |
| --- | --- | --- | --- |
| `dump` | bool | `false` | Dump synthesized PCM through the TEN HTTP TTS base class |
| `dump_path` | string | `/tmp` in `property.json` | PCM dump path |
| `params.api_key` | string | required | GMI Cloud API key |
| `params.model` | string | `inworld-tts-2` | GMI Cloud TTS model id |
| `params.voice` | string | family default | Inworld voice id, MiniMax voice id, or Chatterbox Resemble voice UUID |
| `params.sample_rate` | int32 | `48000` | Output PCM rate: 8000, 16000, 24000, 32000, 44100, or 48000 |
| `params.speed` | float64 | `1.0` | Speaking rate from 0.25 to 4.0; MiniMax from 0.5 to 2.0; Chatterbox has no speed field |
| `params.temperature` | float64 | unset | Inworld temperature from 0.0 to 2.0 |
| `params.timestamp_type` | string | unset | Inworld timestamp request: `WORD` or `CHARACTER` |
| `params.base_url` | string | `https://console.gmicloud.ai` | GMI Cloud console API base URL, restricted to `https://console.gmicloud.ai` |
| `params.poll_interval_secs` | float64 | `2.0` | Seconds between queued-request status polls, at most 60 |
| `params.poll_attempts` | int32 | `90` | Maximum queued-request status polls, at most 1000 |
| `params.timeout_secs` | float64 | `60.0` | HTTP client timeout, at most 600 |
| `params.extra_payload` | object | `{}` | Model fields merged into the GMI payload; text, voice, format, speed, temperature, and timestamp fields cannot be overridden |

## Cancellation and errors

TEN flush calls `GmicloudTTSClient.cancel()`. Cancellation stops the active synthesis task, including queue polling and audio download, then yields `TTS2HttpResponseEventType.FLUSH`. Empty text yields `TTS2HttpResponseEventType.END` with no PCM. HTTP 401 and 403 yield `INVALID_KEY_ERROR`. HTTP 402, 429, 500, malformed JSON, malformed WAV, invalid audio URLs, and downloads over 25 MiB yield `ERROR`.

## Tests

```bash
python -m pip install pytest pytest-asyncio aiohttp pydantic typing-extensions
python -m pytest tests/test_gmicloud_tts.py -q
```

The unit tests use fake GMI HTTP responses. They cover Inworld, MiniMax, and Chatterbox payloads, synchronous and queued audio URLs, PCM down-mix and resampling, empty text, invalid config, HTTP 401, 402, 429, and 500, malformed WAV, cancellation during polling, and model and voice switching.

TEN guarder configs are in `tests/configs/`: `property_basic_audio_setting1.json`, `property_basic_audio_setting2.json`, `property_dump.json`, `property_miss_required.json`, and `property_invalid.json`.

## License

Apache License 2.0 with TEN Framework additional conditions. See [LICENSE](LICENSE).
