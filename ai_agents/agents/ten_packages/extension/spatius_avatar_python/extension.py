#
# This file is part of TEN Framework, an open source project.
# Licensed under the Apache License, Version 2.0.
# See the LICENSE file for more information.
#
import asyncio
import json
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from time import time
from typing import TypedDict

from agora_token_builder.AccessToken import (
    AccessToken,
    kJoinChannel,
    kPublishAudioStream,
    kPublishVideoStream,
)
from ten_runtime import (
    AsyncTenEnv,
    AudioFrame,
    Cmd,
    CmdResult,
    Data,
    StatusCode,
)
from ten_ai_base.config import BaseConfig
from ten_ai_base.const import CMD_PROPERTY_RESULT
from ten_ai_base.message import TTSAudioEndReason
from ten_ai_base.utils import encrypt
from spatius import (
    AgoraEgressConfig,
    AgoraTransportConfig,
    AudioFormat,
    OggOpusEncoderConfig,
    new_prism_session,
    new_spectrum_session,
)

from .avatar_base import AsyncAvatarBaseExtension
from .spectrum_turns import SpectrumTurns

DEFAULT_AUDIO_FORMAT = AudioFormat.OGG_OPUS.value
SUPPORTED_OPUS_SAMPLE_RATES = {8000, 12000, 16000, 24000, 48000}


class SpatiusParams(TypedDict, total=False):
    """User-facing params accepted by the Spatius extension."""

    spatius_api_key: str
    spatius_app_id: str
    spatius_avatar_id: str
    model: str
    agora_uid: str
    agora_token: str
    agora_appid: str
    agora_appcert: str
    agora_channel: str
    region: str
    sample_rate: int | str
    session_expire_minutes: int | str
    audio_format: str


@dataclass
class SpatiusConfig(BaseConfig):
    """Configuration for Spatius Avatar Extension."""

    spatius_api_key: str = ""
    spatius_app_id: str = ""
    spatius_avatar_id: str = ""
    model: str = "prism"
    spectrum_controls: bool = False

    agora_uid: str = ""
    agora_token: str = ""
    agora_appid: str = ""
    agora_appcert: str = ""
    agora_channel: str = ""

    region: str = ""
    sample_rate: int = 24000
    session_expire_minutes: int = 30
    audio_format: str = DEFAULT_AUDIO_FORMAT

    channel: str = ""
    params: SpatiusParams = field(default_factory=dict)

    dump: bool = False
    dump_path: str = ""

    def update_params(self) -> None:
        """Copy user-facing params into normalized config fields."""
        if "spatius_api_key" in self.params:
            self.spatius_api_key = self.params["spatius_api_key"]

        if "spatius_app_id" in self.params:
            self.spatius_app_id = self.params["spatius_app_id"]

        if "spatius_avatar_id" in self.params:
            self.spatius_avatar_id = self.params["spatius_avatar_id"]

        if "model" in self.params:
            self.model = self.params["model"]

        if "agora_uid" in self.params:
            self.agora_uid = self.params["agora_uid"]

        if "agora_token" in self.params:
            self.agora_token = self.params["agora_token"]

        if "agora_appid" in self.params:
            self.agora_appid = self.params["agora_appid"]

        if "agora_appcert" in self.params:
            self.agora_appcert = self.params["agora_appcert"]

        if "agora_channel" in self.params:
            self.agora_channel = self.params["agora_channel"]

        if self._has_value(self.channel):
            self.agora_channel = self.channel

        if "region" in self.params:
            self.region = self.params["region"]

        if "sample_rate" in self.params:
            self.sample_rate = int(self.params["sample_rate"])

        if "session_expire_minutes" in self.params:
            self.session_expire_minutes = int(
                self.params["session_expire_minutes"]
            )

        if "audio_format" in self.params:
            self.audio_format = self.params["audio_format"]

    def validate_params(self) -> None:
        """Validate required configuration parameters."""
        required_fields = {
            "params.spatius_api_key": self.spatius_api_key,
            "params.spatius_app_id": self.spatius_app_id,
            "params.spatius_avatar_id": self.spatius_avatar_id,
            "params.agora_uid": self.agora_uid,
            "params.agora_appid": self.agora_appid,
            "params.agora_channel": self.agora_channel,
        }

        missing_fields = [
            k
            for k, v in required_fields.items()
            if not v or (isinstance(v, str) and not v.strip())
        ]
        if missing_fields:
            raise ValueError(
                f"Missing required fields: {', '.join(missing_fields)}"
            )

        if not self._has_value(self.agora_token) and not self._has_value(
            self.agora_appcert
        ):
            raise ValueError(
                "Either params.agora_token or params.agora_appcert "
                "must be provided"
            )

        if self.sample_rate <= 0:
            raise ValueError("sample_rate must be greater than 0")

        if self.model not in ("prism", "spectrum"):
            raise ValueError("params.model must be prism or spectrum")
        if self.spectrum_controls and self.model != "spectrum":
            raise ValueError("spectrum_controls requires params.model=spectrum")

        try:
            self.audio_format = AudioFormat(self.audio_format).value
        except ValueError as exc:
            allowed = ", ".join(
                audio_format.value for audio_format in AudioFormat
            )
            raise ValueError(
                f"params.audio_format must be one of: {allowed}"
            ) from exc

        if (
            self.audio_format == AudioFormat.OGG_OPUS.value
            and self.sample_rate not in SUPPORTED_OPUS_SAMPLE_RATES
        ):
            supported_rates = ", ".join(
                str(rate) for rate in sorted(SUPPORTED_OPUS_SAMPLE_RATES)
            )
            raise ValueError(
                "Ogg Opus encoding supports sample rates: "
                f"{supported_rates} Hz; got {self.sample_rate} Hz"
            )

        if self.session_expire_minutes <= 0:
            raise ValueError("session_expire_minutes must be greater than 0")

        try:
            uid = int(self.agora_uid)
        except ValueError as exc:
            raise ValueError("params.agora_uid must be an integer") from exc
        if self.model == "spectrum" and not 1 <= uid <= 2**32 - 1:
            raise ValueError(
                "Spectrum requires params.agora_uid in 1..4294967295"
            )

    def resolve_agora_token(self) -> str:
        """Return configured Agora token or generate one from app cert."""
        if self._has_value(self.agora_token):
            return self.agora_token

        # Avatar metadata travels in video SEI, not a separate data stream.
        token = AccessToken(
            self.agora_appid,
            self.agora_appcert,
            self.agora_channel,
            int(self.agora_uid),
        )
        expires_at = int(time()) + self.session_expire_minutes * 60
        token.addPrivilege(kJoinChannel, expires_at)
        token.addPrivilege(kPublishAudioStream, expires_at)
        token.addPrivilege(kPublishVideoStream, expires_at)
        return token.build()

    @staticmethod
    def _has_value(value: str) -> bool:
        return bool(value and value.strip())


class SpatiusAvatarExtension(AsyncAvatarBaseExtension):
    """
    Spatius Avatar Extension.

    Implements 7 required methods from AsyncAvatarBaseExtension.
    All lifecycle management is handled by the base class.
    Uses spatius SDK for communication with Spatius avatar service.
    """

    def __init__(self, name: str):
        super().__init__(name)
        self.config: SpatiusConfig | None = None
        self.session = None
        self.ten_env: AsyncTenEnv | None = None
        self.connection_id = ""
        self.turns: SpectrumTurns | None = None
        self.event_loop: asyncio.AbstractEventLoop | None = None

    def _on_frame_received(self, frame_data: bytes, is_last: bool) -> None:
        """Handle animation frames received from avatar service."""
        if self.ten_env:
            self.ten_env.log_debug(
                f"[Spatius] Frame received: {len(frame_data)} bytes, "
                f"is_last={is_last}"
            )

    def _on_error(self, error: Exception) -> None:
        """Handle errors from avatar service."""
        if self.ten_env:
            self.ten_env.log_error(f"[Spatius] Session error: {error}")
            if self.event_loop:
                self.event_loop.call_soon_threadsafe(
                    self._report_sdk_error,
                    error,
                )

    def _report_sdk_error(self, error: Exception) -> None:
        if not self.ten_env:
            return
        asyncio.create_task(
            self._send_error(
                self.ten_env,
                f"Spatius session error: {error}",
                code=-1,
                error=error,
            )
        )

    def _on_close(self) -> None:
        """Handle session close from avatar service."""
        if self.ten_env:
            self.ten_env.log_info("[Spatius] Session closed by server")

    # ========================================================================
    # REQUIRED METHODS - 7 methods to implement
    # ========================================================================

    async def validate_config(self, ten_env: AsyncTenEnv) -> bool:
        """Validate Spatius configuration."""
        try:
            self.event_loop = asyncio.get_running_loop()
            self.config = await SpatiusConfig.create_async(ten_env)
            self.ten_env = ten_env
            self.config.update_params()
            self.config.validate_params()

            ten_env.log_info(
                "config: [Spatius] "
                "api_key="
                f"{self._masked_api_key()}, "
                f"app_id={self.config.spatius_app_id}, "
                f"avatar_id={self.config.spatius_avatar_id}, "
                f"model={self.config.model}, "
                f"region={self._region() or '(sdk default)'}, "
                f"agora_uid={self.config.agora_uid}, "
                f"agora_token={self._masked_agora_token()}, "
                f"agora_appid={self.config.agora_appid}, "
                f"agora_appcert={self._masked_agora_appcert()}, "
                f"agora_channel={self.config.agora_channel}, "
                f"sample_rate={self.config.sample_rate}, "
                f"audio_format={self.config.audio_format}, "
                "session_expire_minutes="
                f"{self.config.session_expire_minutes}"
            )
            return True

        except Exception as e:
            ten_env.log_error(f"[Spatius] Config validation failed: {e}")
            await self._send_error(
                ten_env,
                f"Spatius config validation failed: {e}",
                code=-1012,
                error=e,
            )
            return False

    def _masked_api_key(self) -> str:
        """Return a redacted Spatius API key for logs."""
        return self._encrypt_config_value(self.config.spatius_api_key)

    def _masked_agora_token(self) -> str:
        """Return a redacted Agora token for logs."""
        if not self.config.agora_token:
            return "(generated from app cert)"
        return self._encrypt_config_value(self.config.agora_token)

    def _masked_agora_appcert(self) -> str:
        """Return a redacted Agora app certificate for logs."""
        return self._encrypt_config_value(self.config.agora_appcert)

    @staticmethod
    def _encrypt_config_value(value: str) -> str:
        if not value:
            return "(empty)"
        return encrypt(value)

    def _region(self) -> str:
        """Return the configured Spatius region."""
        return (self.config.region or "").strip()

    def get_target_sample_rate(self) -> list[int]:
        """Return the configured sample rate expected by spatius SDK."""
        return [self.config.sample_rate]

    async def connect_to_avatar(self, ten_env: AsyncTenEnv) -> None:
        """Connect to Spatius avatar service using spatius SDK."""
        ten_env.log_info(
            f"[Spatius] Connecting (avatar_id={self.config.spatius_avatar_id})"
        )

        avatar_uid = int(self.config.agora_uid)
        agora_token = self.config.resolve_agora_token()

        session_kwargs = {
            "api_key": self.config.spatius_api_key,
            "app_id": self.config.spatius_app_id,
            "avatar_id": self.config.spatius_avatar_id,
            "expire_at": datetime.now(timezone.utc)
            + timedelta(minutes=self.config.session_expire_minutes),
            "sample_rate": self.config.sample_rate,
            "audio_format": AudioFormat(self.config.audio_format),
            "ogg_opus_encoder": self._ogg_opus_encoder_config(),
            "on_error": self._on_error,
            "on_close": self._on_close,
        }
        region = self._region()
        if region:
            session_kwargs["region"] = region

        if self.config.model == "spectrum":
            self.session = new_spectrum_session(
                transport=AgoraTransportConfig(
                    channel_name=self.config.agora_channel,
                    token=agora_token,
                    uid=avatar_uid,
                ),
                **session_kwargs,
            )
        else:
            self.session = new_prism_session(
                agora_egress=AgoraEgressConfig(
                    channel_name=self.config.agora_channel,
                    token=agora_token,
                    uid=avatar_uid,
                    publisher_id=self.config.agora_uid,
                ),
                transport_frames=self._on_frame_received,
                **session_kwargs,
            )

        # Initialize session (obtains authentication token)
        await self.session.init()

        # Establish WebSocket connection
        connection_id = await self.session.start()
        self.connection_id = str(connection_id)
        if self.config.spectrum_controls:
            detail = await self.session.get_avatar_detail()
            self.turns = SpectrumTurns(self.session, detail.available_emotions)
            if self.turns.emotions:
                tool = Cmd.create("tool_register")
                tool.set_property_from_json(
                    "tool",
                    json.dumps(
                        {
                            "name": "set_reply_expression",
                            "description": "Choose the avatar expression before speaking this reply. Omit for the default expression.",
                            "parameters": [
                                {
                                    "name": "emotion",
                                    "type": "string",
                                    "required": True,
                                    "description": "Choose one of: "
                                    + json.dumps(
                                        self.turns.emotions, ensure_ascii=False
                                    ),
                                }
                            ],
                        }
                    ),
                )
                result, err = await ten_env.send_cmd(tool)
                if (
                    err
                    or not result
                    or result.get_status_code() != StatusCode.OK
                ):
                    ten_env.log_warn(
                        "Spatius expression tool was not registered"
                    )
        ten_env.log_info(
            f"[Spatius] Connected successfully (connection_id={connection_id})"
        )

    def _ogg_opus_encoder_config(self) -> OggOpusEncoderConfig | None:
        """Return encoder config when Opus audio is enabled."""
        if self.config.audio_format != AudioFormat.OGG_OPUS.value:
            return None
        return OggOpusEncoderConfig()

    async def disconnect_from_avatar(self, ten_env: AsyncTenEnv) -> None:
        """Disconnect from Spatius avatar service."""
        self.turns = None
        if self.session:
            try:
                await self.session.close()
            except Exception as e:
                ten_env.log_warn(f"[Spatius] Error during disconnect: {e}")
            finally:
                self.session = None
                self.connection_id = ""

        ten_env.log_info("[Spatius] Disconnected")

    async def on_cmd(self, ten_env: AsyncTenEnv, cmd: Cmd) -> None:
        name = cmd.get_name()
        if name not in (
            "prepare_reply",
            "start_of_sentence",
            "end_of_sentence",
            "tool_call",
            "set_reply_expression",
        ):
            return await super().on_cmd(ten_env, cmd)
        try:
            turns = self.turns
            if turns is None:
                raise ValueError("Spectrum controls are not active")
            async with turns.lock:
                if name == "start_of_sentence":
                    self._clear_request_context()
                    await turns.speech_start()
                elif name == "end_of_sentence":
                    await turns.speech_end()
                else:
                    turn, err = cmd.get_property_int("turn_id")
                    if err:
                        raise ValueError("Missing integer turn_id")
                    if name == "prepare_reply":
                        await turns.prepare(turn)
                        self._clear_request_context()
                    else:
                        if (
                            name == "tool_call"
                            and cmd.get_property_string("name")[0]
                            != "set_reply_expression"
                        ):
                            raise ValueError("Unknown avatar tool")
                        path = (
                            "arguments.emotion"
                            if name == "tool_call"
                            else "emotion"
                        )
                        emotion, _ = cmd.get_property_string(path)
                        turns.select(turn, emotion)
            result = CmdResult.create(StatusCode.OK, cmd)
            message = "Expression selected for this reply."
        except Exception as exc:
            message = str(exc)
            ten_env.log_warn(f"Spatius {name}: {message}")
            # A tool rejection is still an LLM result: let the model reply normally.
            status = StatusCode.OK if name == "tool_call" else StatusCode.ERROR
            result = CmdResult.create(status, cmd)
            result.set_property_string("detail", message)
        if name == "tool_call":
            result.set_property_from_json(
                CMD_PROPERTY_RESULT,
                json.dumps({"type": "llmresult", "content": message}),
            )
        await ten_env.return_result(result)

    async def on_audio_frame(
        self, ten_env: AsyncTenEnv, frame: AudioFrame
    ) -> None:
        if not self.config or not self.config.spectrum_controls:
            return await super().on_audio_frame(ten_env, frame)
        turns = self.turns
        turn, err = frame.get_property_int("metadata.turn_id")
        if err or turns is None:
            return
        # Validate before the base class records metadata or reports errors.
        async with turns.lock:
            if turns.open and turn == turns.latest:
                await super().on_audio_frame(ten_env, frame)

    async def accept_audio(self, audio: bytes) -> None:
        if self.turns:
            await self.turns.audio(audio)
        else:
            await super().accept_audio(audio)

    async def on_data(self, ten_env: AsyncTenEnv, data: Data) -> None:
        if not self.turns:
            return await super().on_data(ten_env, data)
        if data.get_name() == "tts_audio_end":
            turn, err = data.get_property_int("metadata.turn_id")
            reason, _ = data.get_property_int("reason")
            if not err:
                async with self.turns.lock:
                    if turn == self.turns.latest:
                        try:
                            await self.turns.finish(
                                turn, reason == TTSAudioEndReason.REQUEST_END
                            )
                        except Exception as exc:
                            await self._send_error(
                                ten_env,
                                f"Failed to end Spectrum reply: {exc}",
                                code=-1,
                                error=exc,
                            )
                        finally:
                            self._clear_request_context()

    async def send_audio_to_avatar(self, audio_data: bytes) -> None:
        """Send audio to Spatius"""
        if self.session:
            if self.ten_env:
                self.ten_env.log_debug(
                    f"[Spatius] Sending audio: {len(audio_data)} bytes"
                )
            await self.session.send_audio(bytes(audio_data), end=False)

    async def send_eof_to_avatar(self) -> None:
        """Send EOF marker to Spatius avatar to signal end of audio stream."""
        if self.session:
            if self.ten_env:
                self.ten_env.log_info("[Spatius] Sending EOF")
            await self.session.send_audio(b"", end=True)

    async def interrupt_avatar(self) -> None:
        """Interrupt current Spatius avatar processing."""
        if self.turns:
            async with self.turns.lock:
                self.turns.open = False
                self.turns.listening = False
                await self.session.interrupt()
            return
        if self.session:
            if self.ten_env:
                self.ten_env.log_info("[Spatius] Interrupting avatar")
            try:
                await self.session.interrupt()
            except Exception as e:
                if self.ten_env:
                    self.ten_env.log_warn(f"[Spatius] Interrupt failed: {e}")

    # ========================================================================
    # OPTIONAL METHODS
    # ========================================================================

    def get_dump_config(self) -> tuple[bool, str]:
        """Return audio dump configuration from config."""
        if self.config:
            return (self.config.dump, self.config.dump_path)
        return (False, "")

    def get_vendor_name(self) -> str:
        return "spatius"

    def get_reporting_session_id(self) -> str:
        return self.config.agora_uid if self.config else ""

    def get_vendor_metadata(self) -> dict:
        if not self.config:
            return {"name": "spatius"}
        vendor_metadata = {
            "name": "spatius",
            "key": (
                encrypt(self.config.spatius_api_key)
                if self.config.spatius_api_key
                else ""
            ),
            "model": self.config.spatius_avatar_id,
            "region": self._region(),
            "mode": self.config.audio_format,
            "avatar_id": self.config.spatius_avatar_id,
            "avatar_session_id": self.connection_id,
            "app_id": self.config.spatius_app_id,
        }
        return {
            key: value
            for key, value in vendor_metadata.items()
            if value not in ("", None)
        }
