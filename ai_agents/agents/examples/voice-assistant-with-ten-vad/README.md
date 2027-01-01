# Voice Assistant (with TEN VAD)

A voice assistant enhanced with TEN Voice Activity Detection (VAD) for improved speech detection and processing.

## Quick Start

1. **Install dependencies:**
   ```bash
   task install
   ```

2. **Run the voice assistant with TEN VAD:**
   ```bash
   task run
   ```

3. **Access the application:**
   - Frontend: http://localhost:3000
   - API Server: http://localhost:8080
   - TMAN Designer: http://localhost:49483

## Try a Spectrum avatar

Set `SPATIUS_API_KEY`, `SPATIUS_APP_ID` and `SPATIUS_AVATAR_ID` alongside the
usual Agora, Azure STT, OpenAI and MiniMax credentials. Use a Spectrum avatar
and an OpenAI model that supports tools. `SPATIUS_AGORA_UID` defaults to `5678`;
keep it distinct from the user and the TEN agent. Supply `AGORA_APP_CERTIFICATE`
or a `SPATIUS_AGORA_TOKEN` for that avatar UID and channel.

After `task install` and `task run`, select `spatius_spectrum_vad` in the
playground (or pass that `graph_name` to `/start`). Only the avatar publishes
reply audio. Ask it to greet you with a fitting expression: the optional
`set_reply_expression` tool lists the labels supported by your avatar.
Without a tool call the avatar uses its default expression.

This example treats VAD speech onset as a barge-in, even for a short overlap.
It sends Spectrum the listening events; it does not wait for or infer a remote
playback-stopped acknowledgement. `voice_assistant` remains the default graph.
