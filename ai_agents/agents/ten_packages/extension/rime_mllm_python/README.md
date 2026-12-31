# Rime Prism realtime speech

`rime_mllm_python` connects TEN's standard MLLM interface to [Rime Prism](https://docs.rime.ai/docs/prism/overview), a speech-to-speech model. It uses `aiohttp` WebSockets and supports Python 3.10.

## Add to an existing realtime app

Start with `ai_agents/agents/examples/voice-assistant-realtime`. Keep its controller, caption collector, and audio connections. No shared extensions or predefined graphs need to change in the repository.

1. Replace the realtime provider dependency in your app's `manifest.json` with the path to this extension, relative to your app directory:

   ```json
   { "path": "../../../ten_packages/extension/rime_mllm_python" }
   ```

2. Replace the existing `v2v` node's addon and properties; remove the previous provider's settings:

   ```json
   {
     "type": "extension",
     "name": "v2v",
     "addon": "rime_mllm_python",
     "property": {
       "api_key": "${env:RIME_API_KEY}",
       "voice": "aurora",
       "prompt": "You are a concise, friendly voice assistant."
     }
   }
   ```

3. Configure `agora_rtc` with `subscribe_audio_sample_rate: 16000` and `subscribe_audio_num_of_channels: 1` for incoming audio. Replies carry their 24 kHz sample rate in TEN audio frames. Keep the existing `streamid_adapter` route to `v2v`.
4. Keep the tool nodes and their `tool_register` connections: tools registered with the controller are offered to Prism, and calls are run through the controller's standard function call flow.
5. Set `RIME_API_KEY` in the backend environment, install TEN dependencies with `tman install`, and install this extension's `requirements.txt` in the app's Python environment. Keep credentials out of source files and browser code.

Changing a local app graph is an application configuration step; this package does not add a second predefined graph or change another provider's defaults.

## Configuration

| Property | Default | Meaning |
| --- | --- | --- |
| `api_key` | `RIME_API_KEY` from `property.json` | Backend Rime API credential. Masked in configuration logs. |
| `endpoint` | `wss://prism.api.rime.ai/v1/realtime` | Prism WebSocket endpoint. Requires TLS except for localhost tests. A redirect answering the upgrade is never followed: it ends the session with `redirect_refused`. |
| `voice` | `aurora` | Prism voice. |
| `prompt` | empty | Instructions for the conversation. |
| `params.speed`, `params.truncation` | unset | Passed to Prism when set. |
| `params.turn_detection` | see below | Prism's turn settings. |
| `startup_timeout` | `10` | Seconds allowed for the WebSocket upgrade and for Prism to accept the first `session.update` of a connection. |
| `retries` | `4` | Failed connections in a row tried again before the session ends. Authentication and protocol refusals are final. |

Prism refuses a whole `session.update` for one field it does not know, so `params` is an allowlist: anything else is dropped with a warning. `params.turn_detection` takes `interrupt_response`, `interrupt_min_words`, `interrupt_phrases`, `acknowledgment_phrases`, `eagerness`, `prism_end_of_turn_timeout_ms` and `end_of_turn_min_silence_ms`. The default `acknowledgment_phrases` (`uh-huh`, `mm-hm`, `yeah`, `okay` and similar) let a reply continue through a backchannel; `[]` restores Prism's own behaviour, where any word interrupts. Only server turn detection is supported.

## Behaviour

- **Caller audio** is sent as it arrives, in whole 40 ms chunks. After 100 ms without caller audio, silence keeps the stream continuous. Up to five seconds are kept while no conversation can take audio.
- **Playback.** Speech is handed on at playback speed, 0.4 s ahead, so the extension knows how much of each reply was heard. Prism is told when the last sample has played (`prism.playback.drained`), which lets it accept the next typed turn without waiting.
- **Captions.** Caller and assistant transcripts are forwarded as partial and final `mllm_server_input_transcript` / `mllm_server_output_transcript` data with `metadata.turn_id`. The replies of one turn, such as a tool filler and its answer, share one caption, which ends when the turn's last sample has played. An interrupted turn's caption ends with `metadata.interrupted: true`.
- **Caller interruption.** When Prism hears the caller over a reply, the reply is cut, Prism is told how many milliseconds were heard (`conversation.item.truncate`), queued nudges are dropped, and `mllm_server_interrupted` is sent so the controller flushes RTC. With `interrupt_response: false` a reply that started with it keeps playing.
- **Flush.** A `flush` command sent to this extension stops Prism as well: the reply is cancelled, truncated at what was heard, and the heard part is put back in Prism's history.
- **Text.** `mllm_client_request_message_item` items are held until `mllm_client_request_create_response`. The last item decides: user text becomes a typed turn, assistant text is said word for word (a greeting or announcement), and earlier items are added as history. A create-response with no item lets Prism speak first. Text waits until Prism is idle; one refused as busy is sent again. Text over 65,536 code points is refused whole.
- **Context.** `mllm_client_set_message_context` sets the conversation history. During a call it replaces the previous context in Prism.
- **Tools.** Registered tools are offered with `session.update`, also when registered during the call. Each call is sent as `mllm_server_function_call`; the output must come back as `mllm_client_function_call_output` within 60 s, or the call is answered with an error. A result over 256 KiB is replaced by an error. Once the reply and every result are in, Prism is asked to continue; if Prism stops waiting, the result is spoken by a nudge on the same turn. A tool registered with `"silent_result": true` (an avatar gesture, say) has nothing to say back, but its round is continued like any other, since the caller may have asked for more; its output is sent with `done; continue with anything else the user asked, and do not mention or confirm this action` added (an output that reports an error is sent unchanged), so Prism goes on with the rest of the request without acknowledging the action. The flag reaches this extension through a controller only with `ten_ai_base` 0.7.67 or later, whose tool metadata carries it. If the caller speaks while a tool runs, nothing is spoken for that round, but the tool still finishes and its real result is sent to Prism, which keeps it as a late result and mentions it only if the caller asks.
- **Reconnection.** A new connection is a new conversation, so the extension keeps the conversation as the caller heard it: context, caller transcripts, typed text, each reply's spoken words (only the heard share of an interrupted one), and tool calls with results. A call without a result is replayed as unknown and never run again. Caller audio and text wait until Prism has acknowledged the replay, 10 s at most. An item Prism refuses is dropped, with the rest of its tool call, and the connection is replaced (`replay_refused`) so the conversation is replayed without it before any input is taken. If the caller's last turn was unanswered, Prism is asked once to continue. `session_ready` is sent once per call.
- **Idle.** A keepalive event is sent after 120 s without any other client event. A session Prism closes for being quiet reopens when the caller speaks or text arrives.

## Errors

Errors are `error` data with TEN's fatal or non-fatal code and the Prism code in `vendor_info`. Messages hold the code, Prism's correlation id and session id, never Prism's own text or credentials. Fatal errors stop the extension's work; the host application decides whether to end the room.

## Tests

After installing TEN and test dependencies (`pytest`), run `tests/bin/start`. The tests drive the extension with `AsyncExtensionTester` against a local WebSocket server standing in for Prism, and need no API key or network.
