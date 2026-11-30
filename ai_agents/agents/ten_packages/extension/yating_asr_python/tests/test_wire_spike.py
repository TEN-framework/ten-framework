import importlib.util
from pathlib import Path
import wave

import pytest


SCRIPT_PATH = (
    Path(__file__).resolve().parents[4] / "scripts" / "yating_asr_wire_spike.py"
)
SPEC = importlib.util.spec_from_file_location(
    "yating_asr_wire_spike", SCRIPT_PATH
)
assert SPEC is not None and SPEC.loader is not None
wire_spike = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(wire_spike)


def _write_wav(
    path: Path,
    *,
    sample_rate: int = 16_000,
    channels: int = 1,
    sample_width: int = 2,
) -> bytes:
    pcm = b"\x01\x02" * 320
    with wave.open(str(path), "wb") as wav_file:
        wav_file.setframerate(sample_rate)
        wav_file.setnchannels(channels)
        wav_file.setsampwidth(sample_width)
        wav_file.writeframes(pcm)
    return pcm


def test_wav_loader_strips_header_and_accepts_exact_yating_audio_format(
    tmp_path,
):
    path = tmp_path / "taiwanese.wav"
    pcm = _write_wav(path)

    assert wire_spike._load_audio(path) == pcm


@pytest.mark.parametrize(
    "parameters,match",
    [
        ({"sample_rate": 8_000}, "16000"),
        ({"channels": 2}, "mono"),
        ({"sample_width": 1}, "16-bit"),
    ],
)
def test_wav_loader_rejects_audio_that_would_waste_a_live_request(
    tmp_path, parameters, match
):
    path = tmp_path / "invalid.wav"
    _write_wav(path, **parameters)

    with pytest.raises(ValueError, match=match):
        wire_spike._load_audio(path)


def test_transcript_normalization_supports_taiwanese_acceptance_keywords():
    transcript = wire_spike._normalize_text("南投縣，鄉土教材！")

    assert wire_spike._normalize_text("南投縣") in transcript
    assert wire_spike._normalize_text("鄉土 教材") in transcript


@pytest.mark.asyncio
async def test_live_gate_rejects_unverifiable_raw_pcm_before_reading_key(
    tmp_path,
):
    path = tmp_path / "taiwanese.pcm"
    path.write_bytes(b"\x01\x02" * 320)
    args = type(
        "Args",
        (),
        {
            "audio": path,
            "connect_timeout": 15.0,
            "finalize_timeout": 15.0,
            "confirm_live": True,
            "expected_keyword": ["南投"],
        },
    )()

    assert await wire_spike._run(args) == 2


@pytest.mark.asyncio
async def test_missing_api_key_error_does_not_log_credential_source(
    tmp_path, monkeypatch, capsys
):
    path = tmp_path / "taiwanese.wav"
    _write_wav(path)
    secret_env_name = "YATING_TEST_PRIVATE_CREDENTIAL"
    monkeypatch.delenv(secret_env_name, raising=False)
    args = type(
        "Args",
        (),
        {
            "audio": path,
            "api_key_env": secret_env_name,
            "connect_timeout": 15.0,
            "finalize_timeout": 15.0,
            "confirm_live": True,
            "expected_keyword": ["南投"],
        },
    )()

    assert await wire_spike._run(args) == 2
    captured = capsys.readouterr()
    assert "missing required API key environment variable" in captured.err
    assert secret_env_name not in captured.out
    assert secret_env_name not in captured.err
