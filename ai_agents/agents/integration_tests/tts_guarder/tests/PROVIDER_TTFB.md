# TTFB guarder references

As of: 2026-11-03 (Asia/Shanghai, UTC+08:00)
Codebase commit: `10c89b121`

HTTP adapters use a simple interval: calling the public client `get()` with
nonempty text through its first nonempty audio `RESPONSE`. This includes
request preparation, connection waiting, DNS/TCP/TLS, and first-audio parsing
and conversion. The base records the interval; adapters need no timing hooks.

The guarder wraps this public adapter input/output boundary, independently
records monotonic times, and does not read production timing state. It is not
a wire-level latency measurement. It requires agreement within 1 ms and the
strict tester send-to-first-audio outer bound for two sequential requests.
Empty responses and non-audio events do not finish the interval.

HTTP coverage: OpenAI, Mistral, Hume, Generic HTTP, Gemini HTTP, Breeze and
Typecast.
Google and Cosy retain their public SDK observers. Azure requires a prepared
native mock SDK library; no independent live Azure reference is claimed.

Run in the container from `ai_agents/` with credentials loaded:

```bash
task tts-guarder-test EXTENSION=openai_tts2_python -- \
  -k test_sequential_requests_ttfb -m api --strict-markers -v --tb=short
```

Replace EXTENSION with the target. Use a prepared local base until the updated
package is published. Do not commit credentials or installed package copies.

## Typecast

`typecast_tts_python` uses the Typecast Python SDK, which owns its aiohttp
session and socket, so its hook observes the adapter `get()` boundary like the
other HTTP adapters. With `enable_words` false the interval is the streaming
request through the first chunk that carries PCM after the 44-byte WAV header.
With `enable_words` true it covers the whole non-streaming synthesis of the
segment, base64 and WAV decoding and the 44.1 kHz to 32 kHz conversion, which
is the latency the extension really adds in that mode. Neither is a socket
measurement. Local fixtures drive the real adapter and SDK against a local HTTP
server in both modes, with a header-only first chunk, a whitespace-only input
and two sequential requests.
