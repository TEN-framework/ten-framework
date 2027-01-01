#
# This file is part of TEN Framework, an open source project.
# Licensed under the Apache License, Version 2.0.
# See the LICENSE file for more information.
#
import asyncio
import json
from unittest.mock import AsyncMock, Mock, call

import pytest
from agora_token_builder.AccessToken import (
    AccessToken,
    kJoinChannel,
    kPublishAudioStream,
    kPublishVideoStream,
)
from spatius import (
    AgoraEgressConfig,
    AgoraTransportConfig,
    AvatarSDKError,
    AvatarSDKErrorCode,
    PrismSession,
    SpectrumSession,
)
from ten_runtime import (
    AsyncExtensionTester,
    AsyncTenEnvTester,
    AudioFrame,
    Cmd,
    StatusCode,
    LogLevel,
    TenError,
    TenErrorCode,
    Data,
)
from ten_ai_base.message import ModuleError


@pytest.mark.parametrize("model", [None, "spectrum"])
@pytest.mark.parametrize("external_token", [None, "test-token"])
def test_agora_session(model, external_token, monkeypatch):
    from ten_packages.extension.spatius_avatar_python import extension as plugin
    from ten_packages.extension.spatius_avatar_python.extension import (
        SpatiusAvatarExtension,
        SpatiusConfig,
    )

    params = {
        "spatius_api_key": "test-key",
        "spatius_app_id": "app",
        "spatius_avatar_id": "avatar",
        "agora_appid": "a" * 32,
        "agora_appcert": "b" * 32,
        "agora_channel": "static-room",
        "agora_uid": "42",
        "session_expire_minutes": 7,
    }
    monkeypatch.setattr(plugin, "time", lambda: 1_800_000_000)
    if external_token:
        params["agora_token"] = external_token
    if model is not None:
        params["model"] = model
    extension = SpatiusAvatarExtension("spatius")
    extension.config = SpatiusConfig(channel="runtime-room", params=params)
    extension.config.update_params()
    extension.config.validate_params()

    session_type = SpectrumSession if model == "spectrum" else PrismSession
    monkeypatch.setattr(session_type, "init", AsyncMock())
    monkeypatch.setattr(session_type, "start", AsyncMock(return_value="id"))
    asyncio.run(extension.connect_to_avatar(Mock()))

    config = extension.session.config
    token = (
        config.transport if model == "spectrum" else config.agora_egress
    ).token
    if external_token:
        assert token == external_token
    else:
        decoded = AccessToken(
            params["agora_appid"], params["agora_appcert"], "runtime-room", 42
        )
        assert decoded.fromString(token)
        assert decoded.build() == token
        assert decoded.messages == {
            kJoinChannel: 1_800_000_420,
            kPublishAudioStream: 1_800_000_420,
            kPublishVideoStream: 1_800_000_420,
        }
    if model == "spectrum":
        assert config.transport == AgoraTransportConfig(
            channel_name="runtime-room", token=token, uid=42
        )
    else:
        assert config.agora_egress == AgoraEgressConfig(
            channel_name="runtime-room",
            token=token,
            uid=42,
            publisher_id="42",
        )


@pytest.mark.parametrize("startup", [True, False])
def test_sdk_error_preserves_vendor_details(startup):
    from ten_packages.extension.spatius_avatar_python.extension import (
        SpatiusAvatarExtension,
    )

    avatar = SpatiusAvatarExtension("avatar")
    error = AvatarSDKError(
        AvatarSDKErrorCode.avatarVersionMismatch,
        "Please select a Spectrum avatar.",
        server_code="AVATAR_VERSION_MISMATCH" if startup else "4012",
    )

    async def scenario():
        sent = asyncio.Event()
        env = Mock(send_data=AsyncMock(side_effect=lambda _: sent.set()))
        avatar.ten_env = env
        if startup:
            avatar._config_valid = True
            avatar.connect_to_avatar = AsyncMock(side_effect=error)
            with pytest.raises(AvatarSDKError) as caught:
                await avatar.on_start(env)
            assert caught.value is error
        else:
            avatar.event_loop = asyncio.get_running_loop()
            avatar._on_error(error)
            await asyncio.wait_for(sent.wait(), timeout=1)
        env.send_data.assert_awaited_once()
        data = env.send_data.await_args.args[0]
        payload = ModuleError.model_validate_json(
            data.get_property_to_json("")[0]
        )
        assert payload.code == -1
        assert payload.vendor_info.code == "avatarVersionMismatch"
        assert payload.vendor_info.message == error.message

    asyncio.run(scenario())


def test_spectrum_turn_controls(monkeypatch):
    from ten_packages.extension.spatius_avatar_python import extension

    sdk = AsyncMock(spec=SpectrumSession)
    sdk.get_avatar_detail.return_value.available_emotions = ("Warm", "Curious")
    monkeypatch.setattr(extension, "new_spectrum_session", lambda **kwargs: sdk)
    avatar = extension.SpatiusAvatarExtension("avatar")
    avatar.config = extension.SpatiusConfig(
        model="spectrum",
        spectrum_controls=True,
        agora_channel="room",
        agora_token="test",
        agora_uid="42",
    )
    env = Mock(
        return_result=AsyncMock(),
        send_data=AsyncMock(),
        send_cmd=AsyncMock(
            return_value=(Mock(get_status_code=lambda: StatusCode.OK), None)
        ),
    )

    async def command(cmd_name, **payload):
        cmd = Cmd.create(cmd_name)
        cmd.set_property_from_json("", json.dumps(payload))
        await avatar.on_cmd(env, cmd)
        return env.return_result.await_args.args[0]

    async def audio(turn, pcm, rate=24000):
        frame = AudioFrame.create("pcm_frame")
        frame.set_sample_rate(rate)
        frame.set_property_from_json("metadata", json.dumps({"turn_id": turn}))
        frame.alloc_buf(len(pcm))
        buf = frame.lock_buf()
        buf[:] = pcm
        frame.unlock_buf(buf)
        await avatar.on_audio_frame(env, frame)

    async def end(turn):
        data = Data.create("tts_audio_end")
        data.set_property_from_json(
            "", json.dumps({"reason": 1, "metadata": {"turn_id": turn}})
        )
        await avatar.on_data(env, data)

    async def scenario():
        avatar._audio_processing_enabled = True
        await avatar.connect_to_avatar(env)
        registered = env.send_cmd.await_args.args[0]
        tool = json.loads(registered.get_property_to_json("tool")[0])
        assert tool["name"] == "set_reply_expression"
        assert "Curious" in tool["parameters"][0]["description"]
        sdk.reset_mock()

        await command("start_of_sentence")
        await command("prepare_reply", turn_id=7)
        bad = await command(
            "set_reply_expression", turn_id=7, emotion="missing"
        )
        assert bad.get_status_code() == StatusCode.ERROR
        selected = await command(
            "tool_call",
            turn_id=7,
            name=tool["name"],
            arguments={"emotion": "Curious"},
        )
        response, err = selected.get_property_to_json("tool_result")
        assert err is None and json.loads(response)["type"] == "llmresult"
        await audio(7, b"aa")
        await command(
            "end_of_sentence"
        )  # Audio already closed the listening turn.
        late = await command("set_reply_expression", turn_id=7, emotion="Warm")
        assert late.get_status_code() == StatusCode.ERROR
        await command("start_of_sentence")
        await command("end_of_sentence")
        await command("prepare_reply", turn_id=8)
        await command("set_reply_expression", turn_id=8, emotion="Warm")
        await command("start_of_sentence")  # Cancel before any audio.
        await command("end_of_sentence")
        await command("prepare_reply", turn_id=9)
        await audio(8, b"xx")
        await audio(9, b"bb")
        await end(8)
        await audio(9, b"cc")
        await end(9)
        assert sdk.method_calls == [
            call.user_speak_start(),
            call.user_speak_end(),
            call.begin_reply("Curious"),
            call.send_audio(b"aa", end=False),
            call.user_speak_start(),
            call.user_speak_end(),
            call.user_speak_start(),
            call.user_speak_end(),
            call.send_audio(b"bb", end=False),
            call.send_audio(b"cc", end=False),
            call.send_audio(b"", end=True),
        ]

        await command("prepare_reply", turn_id=10)
        await audio(10, b"dd")
        await command("start_of_sentence")
        await command("prepare_reply", turn_id=11)
        await audio(10, b"xx", rate=12345)
        await audio(10, b"xx")
        env.send_data.assert_not_awaited()
        sdk.send_audio.side_effect = RuntimeError("send failed")
        await audio(11, b"ee")
        env.send_data.assert_awaited_once()
        error = env.send_data.await_args.args[0]
        payload = ModuleError.model_validate_json(
            error.get_property_to_json("")[0]
        )
        assert payload.id == "11"
        assert payload.metadata["turn_id"] == 11
        assert payload.vendor_info.code == "RuntimeError"
        assert payload.vendor_info.message == "send failed"

    asyncio.run(scenario())


class ExtensionTesterBasic(AsyncExtensionTester):
    async def on_start(self, ten_env: AsyncTenEnvTester) -> None:
        new_cmd = Cmd.create("hello_world")

        ten_env.log(LogLevel.DEBUG, "send hello_world")
        result, err = await ten_env.send_cmd(new_cmd)
        if (
            err is not None
            or result is None
            or result.get_status_code() != StatusCode.OK
        ):
            ten_env.stop_test(
                TenError.create(
                    TenErrorCode.ErrorCodeGeneric,
                    "Failed to send hello_world",
                )
            )
        else:
            ten_env.stop_test()

        ten_env.log(LogLevel.DEBUG, "tester on_start_done")


def test_basic():
    tester = ExtensionTesterBasic()
    tester.set_test_mode_single("spatius_avatar_python")
    err = tester.run()
    if err is not None:
        assert False, err.error_message()


class ExtensionTesterError(AsyncExtensionTester):
    async def on_start(self, ten_env: AsyncTenEnvTester) -> None:
        ten_env.log_info("waiting for config error")

    async def on_data(self, ten_env: AsyncTenEnvTester, data: Data) -> None:
        if data.get_name() != "error":
            return

        payload_json, error = data.get_property_to_json("")
        assert error is None
        payload = ModuleError.model_validate_json(payload_json)
        assert payload.id == "0"
        assert payload.module == "avatar"
        assert payload.code == -1012
        assert payload.vendor_info.vendor == "spatius"
        assert payload.vendor_info.code == "ValueError"
        vendor_metadata = payload.metadata["vendor_metadata"]
        assert vendor_metadata["name"] == "spatius"
        assert all(
            value not in ("", None) for value in vendor_metadata.values()
        )
        assert "url" not in vendor_metadata
        assert "key" not in vendor_metadata
        ten_env.stop_test()


def test_config_error_uses_module_error():
    tester = ExtensionTesterError()
    tester.set_test_mode_single("spatius_avatar_python")
    err = tester.run()
    if err is not None:
        assert False, err.error_message()
