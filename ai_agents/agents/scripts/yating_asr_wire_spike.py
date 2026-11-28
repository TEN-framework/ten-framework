#!/usr/bin/env python3
"""Probe Yating Taiwanese ASR's input-EOF/final-result wire behavior.

The probe never prints the API key or one-time token. It sends raw PCM16 mono
16 kHz audio extracted from a validated WAV/PCM input, then a zero-length
binary frame, and reports the order of final and EOF events before closing the
WebSocket. It performs no retry and is limited to one token and one socket.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
from pathlib import Path
import sys
import time
from typing import Any
import unicodedata
import wave


DEFAULT_AUDIO_PATH = (
    Path(__file__).resolve().parent.parent
    / "ten_packages"
    / "extension"
    / "yating_asr_python"
    / "tests"
    / "fixtures"
    / "local"
    / "16k_zh_tw_news.wav"
)
PIPELINE = "asr-zh-tw-std"
TEN_LANGUAGE = "zh-TW"
TOKEN_URL = "https://asr.api.yating.tw/v1/token"
WEBSOCKET_URL = "wss://asr.api.yating.tw/ws/v1/"
SAMPLE_RATE = 16_000
CHANNELS = 1
SAMPLE_WIDTH_BYTES = 2
CHUNK_SIZE_BYTES = 2000
BYTES_PER_SECOND = SAMPLE_RATE * CHANNELS * SAMPLE_WIDTH_BYTES


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=(
            "Send Taiwanese PCM16/16k/mono audio to Yating's "
            "asr-zh-tw-std pipeline, send an empty binary EOF frame, and "
            "report final/asr_eof ordering."
        )
    )
    parser.add_argument(
        "--audio",
        type=Path,
        default=DEFAULT_AUDIO_PATH,
        help="16 kHz mono PCM16 WAV, or headerless .pcm with those properties",
    )
    parser.add_argument("--api-key-env", default="YATING_ASR_API_KEY")
    parser.add_argument("--connect-timeout", type=float, default=15.0)
    parser.add_argument("--finalize-timeout", type=float, default=15.0)
    parser.add_argument(
        "--expected-keyword",
        action="append",
        default=[],
        help=(
            "Taiwanese news keyword expected in final transcripts; repeat "
            "this option for multiple required keywords"
        ),
    )
    parser.add_argument(
        "--confirm-live",
        action="store_true",
        help=(
            "acknowledge one real token request and one real WebSocket; "
            "without this flag the probe exits before reading the API key"
        ),
    )
    parser.add_argument(
        "--show-transcript",
        action="store_true",
        help="include recognized text in event summaries",
    )
    return parser.parse_args()


def _load_audio(path: Path) -> bytes:
    suffix = path.suffix.lower()
    if suffix == ".wav":
        try:
            with wave.open(str(path), "rb") as wav_file:
                if wav_file.getcomptype() != "NONE":
                    raise ValueError("WAV must contain uncompressed PCM")
                if wav_file.getframerate() != SAMPLE_RATE:
                    raise ValueError("WAV sample rate must be 16000 Hz")
                if wav_file.getnchannels() != CHANNELS:
                    raise ValueError("WAV must be mono")
                if wav_file.getsampwidth() != SAMPLE_WIDTH_BYTES:
                    raise ValueError("WAV samples must be signed 16-bit PCM")
                audio = wav_file.readframes(wav_file.getnframes())
        except (EOFError, wave.Error) as error:
            raise ValueError(f"invalid WAV file: {error}") from error
    elif suffix == ".pcm":
        audio = path.read_bytes()
    else:
        raise ValueError("audio input must have a .wav or .pcm suffix")

    if not audio:
        raise ValueError(f"audio file is empty: {path}")
    if len(audio) % 2:
        raise ValueError("PCM16 audio length must be divisible by two")
    return audio


def _normalize_text(value: str) -> str:
    normalized = unicodedata.normalize("NFKC", value).casefold()
    return "".join(character for character in normalized if character.isalnum())


def _event_summary(
    payload: dict[str, Any],
    *,
    elapsed_ms: int,
    show_transcript: bool,
) -> dict[str, Any]:
    summary: dict[str, Any] = {
        "elapsed_ms": elapsed_ms,
        "top_level_keys": sorted(payload),
    }
    if "status" in payload:
        summary["status"] = payload.get("status")
    if "detail" in payload:
        summary["detail"] = str(payload.get("detail"))[:300]

    pipe = payload.get("pipe")
    if not isinstance(pipe, dict):
        return summary

    summary["pipe_keys"] = sorted(pipe)
    for key in (
        "asr_state",
        "asr_final",
        "asr_eof",
        "asr_confidence",
        "asr_begin_time",
        "asr_end_time",
    ):
        if key in pipe:
            summary[key] = pipe[key]

    sentence = pipe.get("asr_sentence")
    if isinstance(sentence, str):
        summary["asr_sentence_length"] = len(sentence)
        if show_transcript:
            summary["asr_sentence"] = sentence

    words = pipe.get("asr_word_time_stamp")
    if isinstance(words, list):
        summary["asr_word_count"] = len(words)
    return summary


async def _receive_json(ws: Any, timeout: float) -> dict[str, Any]:
    import aiohttp

    message = await asyncio.wait_for(ws.receive(), timeout=timeout)
    if message.type == aiohttp.WSMsgType.TEXT:
        payload = json.loads(message.data)
        if not isinstance(payload, dict):
            raise RuntimeError("vendor message is not a JSON object")
        return payload
    if message.type in (
        aiohttp.WSMsgType.CLOSE,
        aiohttp.WSMsgType.CLOSING,
        aiohttp.WSMsgType.CLOSED,
    ):
        raise RuntimeError(
            f"WebSocket closed before expected event; close_code={ws.close_code}"
        )
    if message.type == aiohttp.WSMsgType.ERROR:
        raise RuntimeError("WebSocket receive error")
    raise RuntimeError(f"unexpected WebSocket message type: {message.type}")


async def _run(args: argparse.Namespace) -> int:
    if args.connect_timeout <= 0 or args.finalize_timeout <= 0:
        print("timeouts must be greater than zero", file=sys.stderr)
        return 2
    if args.confirm_live and args.audio.suffix.lower() != ".wav":
        print(
            "confirmed live validation requires a WAV so its sample rate, "
            "channel count, and sample width can be verified",
            file=sys.stderr,
        )
        return 2

    try:
        audio = _load_audio(args.audio)
    except (OSError, ValueError) as exc:
        print(f"invalid audio input: {exc}", file=sys.stderr)
        return 2

    expected_keywords = [
        keyword.strip() for keyword in args.expected_keyword if keyword.strip()
    ]
    invalid_keywords = [
        keyword for keyword in expected_keywords if not _normalize_text(keyword)
    ]
    if invalid_keywords:
        print(
            "expected keywords must contain letters or numbers",
            file=sys.stderr,
        )
        return 2
    if args.confirm_live and not expected_keywords:
        print(
            "live probe requires at least one --expected-keyword so a token "
            "is never spent on a blind transport-only check",
            file=sys.stderr,
        )
        return 2

    print(
        json.dumps(
            {
                "event": "preflight_ok",
                "audio_path": str(args.audio),
                "audio_bytes": len(audio),
                "audio_duration_seconds": round(
                    len(audio) / BYTES_PER_SECOND, 3
                ),
                "sample_rate": SAMPLE_RATE,
                "channels": CHANNELS,
                "sample_width_bytes": SAMPLE_WIDTH_BYTES,
                "pipeline": PIPELINE,
                "ten_language": TEN_LANGUAGE,
                "chunk_size": CHUNK_SIZE_BYTES,
                "expected_keywords": expected_keywords,
                "maximum_token_requests": 1,
                "maximum_websockets": 1,
                "retries": 0,
            },
            ensure_ascii=False,
        )
    )

    if not args.confirm_live:
        print(
            "live probe disabled; preflight completed without reading the "
            "API key or using Yating quota",
            file=sys.stderr,
        )
        return 0

    api_key = os.environ.get(args.api_key_env, "").strip()
    if not api_key:
        print(
            f"missing API key environment variable: {args.api_key_env}",
            file=sys.stderr,
        )
        return 2

    try:
        import aiohttp
    except ModuleNotFoundError:
        print(
            "aiohttp is required; install the extension dependencies before "
            "running this probe",
            file=sys.stderr,
        )
        return 2

    timeout = aiohttp.ClientTimeout(
        total=None,
        connect=args.connect_timeout,
        sock_connect=args.connect_timeout,
    )
    async with aiohttp.ClientSession(timeout=timeout) as session:
        try:
            async with session.post(
                TOKEN_URL,
                headers={"key": api_key, "Content-Type": "application/json"},
                json={"pipeline": PIPELINE},
                timeout=aiohttp.ClientTimeout(total=args.connect_timeout),
            ) as response:
                status = response.status
                try:
                    token_payload = await response.json()
                except (aiohttp.ContentTypeError, json.JSONDecodeError):
                    token_payload = {}
        except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
            print(
                json.dumps(
                    {
                        "event": "token_request_failed",
                        "error_type": type(exc).__name__,
                    }
                ),
                file=sys.stderr,
            )
            return 3

        if not isinstance(token_payload, dict):
            token_payload = {}
        token = token_payload.get("auth_token")
        if status != 201 or not isinstance(token, str) or not token:
            print(
                json.dumps(
                    {
                        "event": "token_rejected",
                        "http_status": status,
                        "success": token_payload.get("success"),
                    }
                ),
                file=sys.stderr,
            )
            return 3

        print(json.dumps({"event": "token_acquired", "http_status": status}))

        try:
            ws = await session.ws_connect(
                WEBSOCKET_URL,
                params={"token": token},
                timeout=args.connect_timeout,
            )
        except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
            print(
                json.dumps(
                    {
                        "event": "websocket_connect_failed",
                        "error_type": type(exc).__name__,
                    }
                ),
                file=sys.stderr,
            )
            return 4

        started_at = time.monotonic()
        try:
            while True:
                payload = await _receive_json(ws, args.connect_timeout)
                summary = _event_summary(
                    payload,
                    elapsed_ms=int((time.monotonic() - started_at) * 1000),
                    show_transcript=args.show_transcript,
                )
                print(json.dumps(summary, ensure_ascii=False))
                if payload.get("status") == "ok":
                    break
                if payload.get("status") == "error":
                    print("vendor rejected the ASR pipeline", file=sys.stderr)
                    return 4

            for offset in range(0, len(audio), CHUNK_SIZE_BYTES):
                chunk = audio[offset : offset + CHUNK_SIZE_BYTES]
                await ws.send_bytes(chunk)
                await asyncio.sleep(len(chunk) / BYTES_PER_SECOND)

            eof_sent_ms = int((time.monotonic() - started_at) * 1000)
            await ws.send_bytes(b"")
            print(
                json.dumps(
                    {
                        "event": "input_eof_sent",
                        "elapsed_ms": eof_sent_ms,
                    }
                )
            )

            saw_final = False
            saw_eof = False
            final_sentences: list[str] = []
            deadline = time.monotonic() + args.finalize_timeout
            while time.monotonic() < deadline and not saw_eof:
                remaining = max(0.001, deadline - time.monotonic())
                payload = await _receive_json(ws, remaining)
                summary = _event_summary(
                    payload,
                    elapsed_ms=int((time.monotonic() - started_at) * 1000),
                    show_transcript=args.show_transcript,
                )
                print(json.dumps(summary, ensure_ascii=False))
                if payload.get("status") == "error":
                    print("vendor rejected the ASR pipeline", file=sys.stderr)
                    return 5
                pipe = payload.get("pipe")
                if isinstance(pipe, dict):
                    sentence = pipe.get("asr_sentence")
                    if (
                        pipe.get("asr_final") is True
                        and isinstance(sentence, str)
                        and sentence
                    ):
                        saw_final = True
                        final_sentences.append(sentence)
                    if pipe.get("asr_eof") is True:
                        saw_eof = True

            normalized_transcript = _normalize_text("".join(final_sentences))
            keyword_matches = {
                keyword: _normalize_text(keyword) in normalized_transcript
                for keyword in expected_keywords
            }
            all_keywords_matched = all(keyword_matches.values())
            result: dict[str, Any] = {
                "event": "probe_result",
                "saw_non_empty_final": saw_final,
                "saw_asr_eof": saw_eof,
                "required_keyword_matches": keyword_matches,
                "all_required_keywords_matched": all_keywords_matched,
            }
            if args.show_transcript:
                result["final_transcript"] = "".join(final_sentences)
            print(json.dumps(result))
            return 0 if saw_final and saw_eof and all_keywords_matched else 5
        except (
            aiohttp.ClientError,
            asyncio.TimeoutError,
            json.JSONDecodeError,
            RuntimeError,
        ) as exc:
            print(
                json.dumps(
                    {
                        "event": "probe_failed",
                        "error_type": type(exc).__name__,
                        "message": str(exc)[:300],
                    }
                ),
                file=sys.stderr,
            )
            return 5
        finally:
            await ws.close()


def main() -> int:
    return asyncio.run(_run(_parse_args()))


if __name__ == "__main__":
    raise SystemExit(main())
