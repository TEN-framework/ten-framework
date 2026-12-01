# Typecast TTS Extension

Typecast text-to-speech extension for TEN Framework.

The extension uses the official `typecast-python` SDK and Typecast's
`/v1/text-to-speech/stream` endpoint. Typecast streams WAV audio at 32 kHz,
16-bit, mono. The extension strips the initial WAV header and forwards PCM16
mono audio to TEN.

## Configuration

```json
{
  "params": {
    "api_key": "<typecast-api-key>",
    "url": "https://api.typecast.ai",
    "voice_id": "tc_60e5426de8b95f1d3000d7b5",
    "model": "ssfm-v30",
    "output": {
      "audio_format": "wav"
    }
  },
  "chunk_size": 8192
}
```

`output.audio_format` is forced to `wav` because TEN consumes PCM audio frames.
MP3 streaming would require an additional decoder and is intentionally not used.

## Word timestamps

Set the top-level property `enable_words` (default `false`, next to `params`)
to receive word timestamps as `tts_text_result` data:

```json
{
  "params": { "...": "..." },
  "enable_words": true
}
```

Typecast's streaming endpoint returns no timestamps, so with `enable_words`
enabled the extension calls the non-streaming
`/v1/text-to-speech/with-timestamps` endpoint (`granularity=word`) once per
text segment instead. Each segment is synthesized in full before any of its
audio is sent, so the first audio of every sentence waits for the whole
sentence to be generated, which raises time-to-first-byte compared with
streaming.

For each segment the extension sends one `tts_text_result` before that
segment's audio:

- `words[].start_ms` is on the request's audio timeline in milliseconds: 0 is
  the first audio of the `request_id`, and later segments of the same request
  are offset by the audio already produced for it.
- Audio frames carry the same clock in `timestamp`: 0 for the request's first
  frame, then the duration of the PCM sent before each frame. The endpoint
  returns 44.1 kHz WAV, which is converted to the 32 kHz output.
- A `" "` word with `duration_ms` 0 is inserted between words, so the
  concatenated `text` is space separated.
- `metadata` carries the request metadata plus `turn_seq_id` (0, 1, 2, ... per
  request) and `turn_status` (1 on the result that ends the request, else 0).
- `text_result_end` is `true` on the result for the segment with
  `text_input_end`. If that final segment has no text, an empty result with
  `text_result_end: true` is sent so the transcript is closed.

`enable_words` is not sent to Typecast. With it disabled the extension uses the
streaming endpoint and sends no text results.

## Validation

```bash
tman -y install --standalone
./tests/bin/start
```

From `ai_agents/`, with `TYPECAST_API_KEY` set, the TTS guarder runs against
the configurations in `tests/configs`. `property_subtitle_alignment.json`
enables `enable_words` for the subtitle alignment case:

```bash
task tts-guarder-test EXTENSION=typecast_tts_python -- \
  --enable_subtitle_alignment=True
```
