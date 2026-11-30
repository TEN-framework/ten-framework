import pytest

from .mock import audio_frame, make_extension


@pytest.mark.asyncio
async def test_ttfw_starts_only_after_first_chunk_reaches_transport():
    extension, client = make_extension()

    for _ in range(6):
        await extension._consume_audio_frame(
            extension.ten_env,
            audio_frame(bytes(320), session_id="session"),
        )
        assert extension.first_audio_time is None
        assert not client.sent

    await extension._consume_audio_frame(
        extension.ten_env,
        audio_frame(bytes(320), session_id="session"),
    )

    assert extension.first_audio_time is not None
    assert [len(chunk) for chunk in client.sent] == [2000]
    assert len(extension._pending_audio) == 240


@pytest.mark.asyncio
async def test_audio_timeline_counts_only_successfully_sent_pcm_chunks():
    extension, client = make_extension()
    payload = bytes(3200)
    assert await extension.send_audio(audio_frame(payload), "session")

    assert [len(chunk) for chunk in client.sent] == [2000]
    assert len(extension._pending_audio) == 1200
    assert extension.audio_timeline.total_user_audio_duration == 62

    async with extension._io_lock:
        await extension._flush_pending_locked(include_remainder=True)
    assert [len(chunk) for chunk in client.sent] == [2000, 1200]
    assert extension.audio_timeline.total_user_audio_duration == 100


def test_vendor_metadata_contains_no_api_key_or_one_time_token():
    extension, _ = make_extension()
    metadata = extension.vendor_metadata()
    assert metadata["pipeline"] == "asr-zh-tw-std"
    assert metadata["language"] == "zh-TW"
    assert "api_key" not in metadata
    assert "token" not in metadata["url"]
