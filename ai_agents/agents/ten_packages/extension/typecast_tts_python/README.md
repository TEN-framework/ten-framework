# Typecast TTS Extension

Typecast text-to-speech extension for TEN Framework.

The extension uses the official `typecast-python` SDK and Typecast's
`/v1/text-to-speech/stream` endpoint. Typecast streams WAV audio at 32 kHz,
16-bit, mono. The extension strips the initial WAV header and forwards PCM16
mono audio to TEN.

## Python compatibility

Python 3.11 through 3.14 uses the standard SDK from PyPI. For TEN's existing
Python 3.10 environment, `requirements.txt` selects a SHA256-pinned
`0.5.3+ten310.1` compatibility wheel from the SDK repository's separate TEN
prerelease. It contains the same SDK source as 0.5.3 with adjusted package
metadata; dependency minimums are unchanged.

This exception is limited to the TEN integration. It does not restore general
SDK support or security maintenance for end-of-life Python 3.10. No shared TEN
Python runtime or builder changes are required.

The extension imports `audioop`, which Python 3.13 and later no longer include.
The SDK's support for those Python versions does not by itself establish that
the TEN extension can run there. The TEN runtime validation below used Python
3.10; Python 3.13 and later were not validated for this extension.

## Configuration

Install `requirements.txt` to select the SDK dependency for the Python version.
Set `params.model` to `ssfm-v21`, `ssfm-v30` (default), or `ssfm-v31`.
For SSFM 3.1, select a voice compatible with that model.


```json
{
  "params": {
    "api_key": "<typecast-api-key>",
    "url": "https://api.typecast.ai",
    "voice_id": "tc_60e5426de8b95f1d3000d7b5",
    "model": "ssfm-v30",
    "output": {
      "audio_format": "wav",
      "remove_silence_ms": 0
    }
  },
  "chunk_size": 8192
}
```

`output.audio_format` is forced to `wav` because TEN consumes PCM audio frames.
MP3 streaming would require an additional decoder and is intentionally not used.

### Silence removal

Set `params.output.remove_silence_ms` in this extension's `property.json`, or
under `property.params.output` on the `typecast_tts_python` node in your graph's
`property.json`. The example above opts in with `0`; this is not a required
setting or an automatically selected value.

The value is an integer from **0 to 1000 milliseconds** specifying how much
detected silence to **retain**, rather than how much to remove:

- `0`: remove detected silence for tighter speech playback.
- A positive value, for example `200`: retain that duration of detected silence
  when applying Typecast's silence processing, allowing more breathing room.
- Omitted (or `null` in the SDK configuration): disable this duration-based
  processing and preserve the service's unprocessed silence behavior. The
  extension's shipped default omits the setting.

Choose the value for the desired pacing; it does not need to stay at `0`.
The extension forwards the configured value on each synthesis call, without
switching it based on text or runtime conditions. Update the graph configuration
and restart the extension to apply a different setting.

Typecast performs the silence processing on the server. Changing the setting
can change the returned PCM length and pause timing; it does not change the
32 kHz PCM16 mono format or TEN's chunk size. Audio-end duration is calculated
from PCM actually emitted, so shorter returned audio produces a shorter media
duration. This setting does not guarantee lower time to first byte.

See the [Typecast Python SDK documentation](https://typecast.ai/docs/sdk/python).
`params.seed` is no longer supported; remove it from existing configurations.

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
- `metadata` carries the request metadata plus `turn_seq_id` and
  `turn_status` (1 on the result that ends the request, else 0). If the
  segment's `tts_text_input` metadata has a `turn_seq_id`, its result carries
  that value, so a caller that numbers text it does not send to TTS keeps its
  captions in order; otherwise segments are numbered 0, 1, 2, ... per request.
- `text_result_end` is `true` on the result for the segment with
  `text_input_end`. A segment with no text gets an empty result, so the
  sequence has no gap and an empty final segment still closes the transcript.

A flush cancels the timestamps request in flight, so the next request starts
at once. Typecast API errors are reported by HTTP status only; the response
body, which can repeat the request text, is neither logged nor sent.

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
