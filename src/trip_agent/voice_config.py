"""Configuration and trusted identity boundaries for the voice example."""

from typing import Self

from pydantic import (
    AnyHttpUrl,
    BaseModel,
    ConfigDict,
    Field,
    SecretStr,
    ValidationError,
    field_validator,
    model_validator,
)
from pydantic_settings import BaseSettings, SettingsConfigDict

from trip_agent.cli import normalize_user_id


class VoiceConfigurationError(ValueError):
    """Invalid voice configuration, described without exposing supplied values."""


class VoiceSettings(BaseSettings):
    """Voice settings; Redis credentials are required only when memory is enabled."""

    model_config = SettingsConfigDict(env_file=".env", extra="ignore", allow_inf_nan=False)

    openai_api_key: SecretStr
    trip_agent_user_id: str = "traveler"
    voice_memory_enabled: bool = False
    voice_memory_timeout: float = Field(default=1.5, gt=0, le=30)
    voice_memory_startup_timeout: float = Field(default=10.0, gt=0, le=120)
    voice_llm_model: str = "gpt-4.1-mini"
    voice_stt_model: str = "gpt-4o-mini-transcribe"
    voice_tts_model: str = "gpt-4o-mini-tts"
    voice_tts_voice: str = "ash"
    redis_agent_memory_endpoint: AnyHttpUrl | None = None
    redis_agent_memory_store_id: str | None = None
    redis_agent_memory_api_key: SecretStr | None = None

    @field_validator(
        "trip_agent_user_id",
        "voice_llm_model",
        "voice_stt_model",
        "voice_tts_model",
        "voice_tts_voice",
        "redis_agent_memory_store_id",
    )
    @classmethod
    def non_blank_text(cls, value: str | None) -> str | None:
        if value is None:
            return None
        if not value.strip():
            raise ValueError("must not be blank")
        return value.strip()

    @field_validator("openai_api_key", "redis_agent_memory_api_key")
    @classmethod
    def non_blank_secret(cls, value: SecretStr | None) -> SecretStr | None:
        if value is None:
            return None
        if not value.get_secret_value().strip():
            raise ValueError("must not be blank")
        return SecretStr(value.get_secret_value().strip())

    @field_validator("redis_agent_memory_endpoint")
    @classmethod
    def https_memory_endpoint(cls, value: AnyHttpUrl | None) -> AnyHttpUrl | None:
        if value is not None and value.scheme != "https":
            raise ValueError("must use https")
        return value

    @model_validator(mode="after")
    def require_enabled_memory_credentials(self) -> Self:
        if self.voice_memory_enabled and not all(
            (
                self.redis_agent_memory_endpoint,
                self.redis_agent_memory_store_id,
                self.redis_agent_memory_api_key,
            )
        ):
            raise ValueError("Redis endpoint, store ID, and API key are required for voice memory")
        return self


class VoiceIdentity(BaseModel):
    """A memory owner and the sole LiveKit participant allowed to speak for them."""

    model_config = ConfigDict(frozen=True, strict=True)

    user_id: str = Field(pattern=r"^[a-zA-Z0-9-]{1,64}$")
    participant_identity: str | None = Field(default=None, min_length=1, max_length=256)

    @field_validator("participant_identity")
    @classmethod
    def non_blank_participant(cls, value: str | None) -> str | None:
        if value is not None and not value.strip():
            raise ValueError("must not be blank")
        return value


def load_voice_settings() -> VoiceSettings:
    """Load settings with safe error text suitable for worker logs."""
    try:
        return VoiceSettings()
    except ValidationError as error:
        fields = sorted(
            {
                ".".join(str(part) for part in item["loc"]) or "Redis memory credentials"
                for item in error.errors(include_input=False)
            }
        )
        raise VoiceConfigurationError(
            f"Invalid voice configuration: {', '.join(fields)}. Check .env."
        ) from None


def resolve_identity(metadata: str, *, is_console: bool, console_user_id: str) -> VoiceIdentity:
    """Use local demo identity in console mode, trusted dispatch metadata in rooms."""
    if is_console:
        return VoiceIdentity(user_id=normalize_user_id(console_user_id))
    try:
        identity = VoiceIdentity.model_validate_json(metadata)
    except ValidationError:
        raise VoiceConfigurationError(
            "Room dispatch metadata must contain a valid user_id and, optionally, "
            "participant_identity. Authorize this identity before dispatch."
        ) from None
    return identity.model_copy(
        update={"participant_identity": identity.participant_identity or identity.user_id}
    )
