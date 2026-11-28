# ASR Guarder Integration Test

This test framework verifies that ASR extensions establish connections after startup and process real audio files correctly.
It supports multiple ASR backends (Azure ASR, Oracle ASR, etc.) through parameterized configuration.

## Supported ASR Extensions

| Extension | Parameter | Required Environment Variables |
|-----------|-----------|-------------------------------|
| Azure ASR | `azure_asr_python` | `AZURE_ASR_API_KEY`, `AZURE_ASR_REGION` |
| Oracle ASR | `oracle_asr_python` | `OCI_TENANCY`, `OCI_USER`, `OCI_FINGERPRINT`, `OCI_KEY_FILE`, `OCI_COMPARTMENT_ID`, `OCI_REGION` |
| Yating ASR | `yating_asr_python` | `YATING_ASR_API_KEY`, `YATING_ASR_GUARDER_AUDIO_FILE` |

## Environment Variables

### Azure ASR

```bash
export AZURE_ASR_API_KEY=your_azure_api_key_here
export AZURE_ASR_REGION=eastus
```

### Oracle ASR

```bash
export OCI_TENANCY=your_tenancy_ocid
export OCI_USER=your_user_ocid
export OCI_FINGERPRINT=your_api_key_fingerprint
export OCI_KEY_FILE=/path/to/your/oci_api_key.pem
export OCI_COMPARTMENT_ID=your_compartment_ocid
export OCI_REGION=us-ashburn-1
```

### Yating ASR

```bash
export YATING_ASR_API_KEY=your_yating_api_key_here
export YATING_ASR_GUARDER_AUDIO_FILE=/absolute/path/to/16k_zh_tw_news.pcm
```

The Yating audio override must be headerless, non-empty, signed 16-bit
little-endian PCM containing Taiwanese speech at 16 kHz mono. The profile
rejects WAV input and malformed PCM before the extension starts. It selects the
`asr-zh-tw-std` configuration, expects `zh-TW`, and skips
`test_multi_language` because Yating does not support switching languages in a
single ASR configuration.

Or create a `.env` file in the project root with the corresponding variables.

## Audio File

The test uses real PCM audio files:
- **File**: `tests/test_data/16k_en_us.pcm` (English), `tests/test_data/16k_zh_cn.pcm` (Chinese)
- **Format**: 16-bit PCM, 16kHz sample rate, mono
- **Content**: "hello world" in English / Chinese speech

Provider profiles may override the default file and expected language. Yating
requires the explicit `YATING_ASR_GUARDER_AUDIO_FILE` override; no Taiwanese
audio fixture is committed to this repository.

## Running the Tests

### Azure ASR (default)

```bash
task asr-guarder-test
# or explicitly:
task asr-guarder-test EXTENSION=azure_asr_python
```

### Oracle ASR

```bash
task asr-guarder-test EXTENSION=oracle_asr_python
```

### Yating ASR

Yating issues a one-time token per WebSocket. Run one case at a time under an
explicitly approved live-service budget:

```bash
task asr-guarder-test EXTENSION=yating_asr_python -- \
  -k test_connection_status
```

### Running a specific test

```bash
task asr-guarder-test EXTENSION=oracle_asr_python -- -k test_connection_timing
```

## Test Cases

| Test | Description |
|------|-------------|
| `test_connection_timing` | Verifies ASR extension establishes connection and processes audio |
| `test_connection_status` | Validates `connection_status_changed` events (`connecting` and `connected` and `disconnected`) and payload structure |
| `test_asr_result` | Validates ASR result fields, language detection, and ID consistency across multiple sends |
| `test_asr_finalize` | Tests `asr_finalize` signal handling and `asr_finalize_end` response |
| `test_same_session_finalize_reconnect` | Repeats audio -> finalize twice in one session and requires a second non-empty result |
| `test_reconnection` | Tests reconnection mechanism with invalid credentials |
| `test_vendor_error` | Validates vendor error detection and error message format |
| `test_multi_language` | Tests English and Chinese language processing |
| `test_dump` | Verifies audio dump functionality and file content integrity |
| `test_metrics` | Validates TTFW/TTLW metrics and finalize flow |
| `test_audio_timestamp` | Validates `start_ms` and `duration_ms` timestamp accuracy |
| `test_long_duration_stream` | Tests extended streaming (>5 min) without timeout errors (skipped by default) |

## Expected Behavior

The test will:
1. Start the ASR extension with the specified config
2. Read and send real PCM audio frames from the test file
3. Verify the extension connects to the ASR service
4. Handle connection errors gracefully (for invalid credential tests)
5. Validate ASR result structure and content

### Authentication Error (Expected for invalid config tests)

When using invalid credentials, you'll see authentication errors.
This is expected behavior and indicates the error handling is working correctly.

## Audio Processing Details

- **Chunk Size**: 320 bytes per frame
- **Sleep Interval**: 0.01 seconds between frames
- **Audio Format**: 16-bit PCM, 16kHz, mono
