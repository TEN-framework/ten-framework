# Spatius Avatar for TEN

This extension streams TEN audio to Spatius and publishes avatar output to an
Agora channel. Existing graphs use Prism (V2) by default. To use Spectrum (V3),
set `model` to `"spectrum"` in the avatar node's `property.params` and provide
the `spatius_avatar_id` for your Spectrum avatar.

Both models use the existing Agora credentials. Spectrum requires a numeric
`agora_uid` from 1 through 4294967295 and an Agora token that authorizes that
UID in the target channel. The extension can also generate the token from the
configured Agora app certificate.

### Expressions and VAD (Spectrum only)

The [VAD example](../../../examples/voice-assistant-with-ten-vad/) sets the
avatar node's `spectrum_controls` property to `true`. In this opt-in mode the
main controller forwards `start_of_sentence` when it accepts a barge-in and
`end_of_sentence` when the user stops. Do not route raw VAD onset to the avatar
if your application allows backchannels without interrupting playback.

For each reply send `prepare_reply` with a new, increasing integer `turn_id`.
Route `tool_register` to your LLM controller. For a `set_reply_expression` tool
call the controller supplies the same `turn_id` outside the model's `arguments`.
Scripts can instead send the `set_reply_expression` TEN command directly, e.g.
`{"turn_id": 7, "emotion": "Warm"}` if the avatar advertises `Warm`.
Select before sending audio; an interrupted or started reply cannot change
expression. No selection uses the default. A greeting needs no VAD events.

Put the same `metadata.turn_id` on `tts_text_input` and route the TTS node's
`pcm_frame` and `tts_audio_end` to the avatar. Untagged and stale frames are
ignored in this mode. The end event closes input, not remote playback.
