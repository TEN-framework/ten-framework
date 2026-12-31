# Local FunASR speech recognition for TEN

Use \`funasr_asr_python\` to transcribe 16 kHz mono PCM16 in a TEN graph.
The default [SenseVoiceSmall](https://github.com/modelscope/FunASR) model
runs locally on CPU and needs no API key. The first start downloads the
model. Allow time and disk space for that download, or set \`params.model\`
to an existing local model directory.

## Setup

Install a compatible PyTorch and torchaudio pair for your CPU or CUDA
environment first. Then install the extension requirements from this
directory in the TEN Python environment.

\`\`\`sh
python -m pip install -r requirements.txt
\`\`\`

Use a current TEN setup with the ASR connection lifecycle API.
Use the supplied \`property.json\` for CPU inference. To select a different
device or language, change these entries under \`params\`.

| Parameter | Default | Meaning |
| --- | --- | --- |
| \`model\` | \`iic/SenseVoiceSmall\` | Model ID or local model directory. |
| \`device\` | \`cpu\` | Use \`cuda\` with a compatible GPU installation. |
| \`language\` | \`auto\` | SenseVoice also accepts \`zh\`, \`yue\`, \`en\`, \`ja\` and \`ko\`. |
| \`use_itn\` | \`true\` | Apply inverse text normalization. |
| \`sample_rate\` | \`16000\` | Resample other input rates before sending frames. |

## Handling a turn

Send \`asr_finalize\` at the end of each turn for prompt results. The
extension processes complete samples and emits final \`asr_result\` messages
before \`asr_finalize_end\`. Results carry segment offsets and durations.
There are no partial results or word-level timestamps.

For graphs without explicit finalization, a quiet tail of 600 ms after
speech can end a segment once at least a second is buffered. If your audio
source stops sending frames, explicitly finalize the turn. Continuous audio is
split at 30 seconds. Digital silence advances the clock without producing
text. A failed inference reports a non-fatal error for that window and leaves
the model available for the next turn.
