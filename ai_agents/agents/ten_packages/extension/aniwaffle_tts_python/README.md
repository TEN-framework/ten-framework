# Aniwaffle TTS extension

Streams English and Japanese speech from [Aniwaffle](https://aniwaffle.com)
into a TEN graph over the Aniwaffle WebSocket API. One voice speaks both, such
as "Can you hear me?" and "聞こえますか？". Text is sent as soon as it can be
spoken, so speech can start before the LLM has finished the reply.

## Setup

1. Create an API key in the Aniwaffle console.
2. Set it as `ANIWAFFLE_API_KEY` in `ai_agents/.env`. A container that already
   runs must be created again to see it.
3. Add the extension to the `dependencies` of your app's `manifest.json`. The
   path is right for an app like `agents/examples/websocket-example/tenapp`:

   ```json
   { "path": "../../../ten_packages/extension/aniwaffle_tts_python" }
   ```

4. Use it as the `tts` node of your graph in `property.json`:

   ```json
   {
     "type": "extension",
     "name": "tts",
     "addon": "aniwaffle_tts_python",
     "extension_group": "tts",
     "property": {
       "params": {
         "api_key": "${env:ANIWAFFLE_API_KEY}",
         "model": "waffle:0.1-flash-preview",
         "voice_id": "builtin_voice_068",
         "sample_rate": 24000
       }
     }
   }
   ```

5. Install the app again (`task install`) so the dependency is picked up.

## Properties

| Property | Default | Description |
| --- | --- | --- |
| `params.api_key` | empty | Aniwaffle API key, required |
| `params.model` | `waffle:0.1-flash-preview` | Model id |
| `params.voice_id` | `builtin_voice_068` | Kohana. Use a voice whose `output_formats` in `GET /v1/voices` include `pcm_24000` and `pcm_48000` |
| `params.sample_rate` | `24000` | `24000`, `44100` or `48000` |
| `params.max_request_chars` | `500` | Longest text of one Aniwaffle request, 100 to 20000 UTF-16 units. Raise it if your plan allows more |
| `params.realtime` | not set | `true` asks for realtime priority |
| `params.base_url` | `wss://aniwaffle.com` | API origin. `wss://jp.aniwaffle.com` is the Japan region |
| `params.url` | empty | Full WebSocket URL, replaces `params.base_url` |
| `url` | empty | Same, and replaces `params.url` |
| `dump`, `dump_path` | `false`, `/tmp` | Write the audio of each request to its own `aniwaffle_dump_*.pcm` file |

Other names in `params` are refused at the start if they have a value, so a
typing error does not go unnoticed. The [API reference](https://aniwaffle.com/docs/api-tts-stream)
describes the request fields.

The key in `ANIWAFFLE_API_KEY` is only sent to `aniwaffle.com` and
`jp.aniwaffle.com`. For another address, set `params.api_key` to the key of
that address. It must use `wss://`, except on the local machine. Redirects are
not followed.

## Behavior

- Output is signed 16-bit little-endian PCM at `params.sample_rate`.
- One Aniwaffle connection carries one request. The next connection is opened
  when the current one has ended. A request that follows at once may wait for
  the handshake.
- `tts_flush` closes the active connection, and no audio of the interrupted
  request follows its `tts_audio_end`. The player decides when it is silent: the
  web page of the `websocket-example` app still plays the audio it already has.
- A fatal error ends its request at once with reason `ERROR`, also when more of
  its text is still to come.
- Text of an interrupted or failed request that comes later is dropped, up to
  and including its last text. For this the extension remembers up to 16 IDs
  that await their last text. Use a new ID for each request: an ID cannot be
  used again right after its request.
- [Tags](https://aniwaffle.com/docs/emotion-tags) such as `<happy>...</happy>`
  and `[laughing]` direct the voice. Other `<`, `[` and `\` are spoken as
  text. A Markdown link keeps its words, and a `<think>` block at the start of
  a request is dropped, because some LLM extensions pass it on.
- The end of a text part waits for the next part if it may be half a tag or
  link. Text without letters or digits waits for words, and is not sent alone.
- Text over `max_request_chars` is split after a sentence, else after a word,
  else inside it. A tag that spans the split is closed and opened again.
- There are at most three retries. Before text is sent, a failed connection is
  retried. After sending text, the client retries only a retryable rate-limit
  refusal received before any audio, with a wait of at most six seconds. If
  delivery is uncertain, the request fails and some audio may be billed. Audio
  already made may also be billed after a `tts_flush`.
- Fatal errors (`-1000`): a wrong configuration, a refused key, an empty
  balance, an unknown voice or model. Requests then fail at once, without a
  new connection, until the graph is started again. The last failed attempt is
  also fatal for its request, but the next request tries again.
- Other errors are non-fatal (`1000`). A request that lost a part of its text
  ends with reason `ERROR`.
- The web page of the `websocket-example` app plays all audio at 16 kHz
  whatever the graph reports, so 24 kHz speech sounds slow and low. In
  `agents/examples/websocket-example/frontend/src/hooks/useAudioPlayer.ts`,
  use `new AudioPlayer({ ...DEFAULT_AUDIO_CONFIG, sampleRate: 24000 })`.

## Data

The extension sends the text to speak, the request options above and the API
key to Aniwaffle, or to the address you configure. Connections to the two hosts
above also carry the header `X-Aniwaffle-Client: ten/<extension version>`,
which says nothing about the user or the app. See the [privacy policy](https://aniwaffle.com/privacy).

Its log line of the configuration has no key. TEN itself logs the text of each
request. The extension writes audio to a local file only if `dump` is on.
Aniwaffle may keep the audio in the history of your workspace.

## Tests

From `ai_agents/`:

```bash
# Local tests with a fake server, no key needed
task test-extension EXTENSION=agents/ten_packages/extension/aniwaffle_tts_python

# Guarder tests against the real API, needs ANIWAFFLE_API_KEY
pip install "pytest-asyncio>=0.24,<2"  # two guarder tests need it
task tts-guarder-test EXTENSION=aniwaffle_tts_python -- -rs
```
