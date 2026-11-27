"""Voice configuration and trusted dispatch identity boundaries."""

import pytest
from pydantic import ValidationError

from trip_agent.voice_config import (
    VoiceConfigurationError,
    VoiceSettings,
    load_voice_settings,
    resolve_identity,
)


@pytest.fixture(autouse=True)
def clean_voice_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep test settings independent of the developer's credentials."""
    import os

    for name in os.environ:
        if name.startswith(("VOICE_", "REDIS_AGENT_MEMORY_", "TRIP_AGENT_", "OPENAI_")):
            monkeypatch.delenv(name)


def test_memory_is_opt_in_and_needs_no_redis_credentials() -> None:
    settings = VoiceSettings(_env_file=None, openai_api_key="test-key")
    assert settings.voice_memory_enabled is False
    assert settings.redis_agent_memory_endpoint is None
    assert settings.voice_stt_model == "gpt-4o-mini-transcribe"
    assert settings.voice_tts_model == "gpt-4o-mini-tts"
    assert settings.voice_memory_startup_timeout == 10.0
    assert settings.voice_memory_timeout == 1.5


def test_startup_timeout_is_configured_independently(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("VOICE_MEMORY_STARTUP_TIMEOUT", "20")
    monkeypatch.setenv("VOICE_MEMORY_TIMEOUT", "0.5")
    settings = VoiceSettings(_env_file=None, openai_api_key="test-key")
    assert settings.voice_memory_startup_timeout == 20.0
    assert settings.voice_memory_timeout == 0.5


def test_memory_enabled_requires_all_redis_credentials() -> None:
    with pytest.raises(ValidationError, match="Redis"):
        VoiceSettings(_env_file=None, openai_api_key="test-key", voice_memory_enabled=True)


def test_settings_trim_values_and_accept_explicit_memory_configuration() -> None:
    settings = VoiceSettings(
        _env_file=None,
        openai_api_key=" test-key ",
        voice_memory_enabled=True,
        redis_agent_memory_endpoint="https://memory.example.test",
        redis_agent_memory_store_id=" store-1 ",
        redis_agent_memory_api_key=" memory-key ",
        trip_agent_user_id=" Maya Chen ",
    )
    assert settings.redis_agent_memory_store_id == "store-1"
    assert settings.openai_api_key.get_secret_value() == "test-key"
    assert settings.redis_agent_memory_api_key.get_secret_value() == "memory-key"
    assert settings.trip_agent_user_id == "Maya Chen"


@pytest.mark.parametrize(
    "override",
    [
        {"openai_api_key": " "},
        {"voice_llm_model": " "},
        {"voice_tts_voice": " "},
        {"voice_memory_timeout": 0},
        {"voice_memory_timeout": float("nan")},
        {"voice_memory_startup_timeout": 0},
        {"voice_memory_startup_timeout": float("inf")},
        {"redis_agent_memory_endpoint": "http://memory.example.test"},
    ],
)
def test_invalid_voice_settings_are_rejected(override: dict[str, object]) -> None:
    values = {"openai_api_key": "test-key", **override}
    with pytest.raises(ValidationError):
        VoiceSettings(_env_file=None, **values)


def test_configuration_error_does_not_echo_input_or_credentials(
    monkeypatch: pytest.MonkeyPatch, tmp_path: object
) -> None:
    monkeypatch.chdir(str(tmp_path))
    monkeypatch.setenv("OPENAI_API_KEY", "private-key")
    monkeypatch.setenv("VOICE_MEMORY_TIMEOUT", "secret-bad-value")
    with pytest.raises(VoiceConfigurationError) as captured:
        load_voice_settings()
    assert "voice_memory_timeout" in str(captured.value)
    assert "private-key" not in str(captured.value)
    assert "secret-bad-value" not in str(captured.value)


def test_console_uses_same_normalized_owner_as_text_cli() -> None:
    identity = resolve_identity("", is_console=True, console_user_id="Maya Chen")
    assert identity.user_id == "maya-chen"
    assert identity.participant_identity is None


def test_room_identity_comes_from_dispatch_and_binds_a_participant() -> None:
    identity = resolve_identity(
        '{"user_id":"maya-chen", "participant_identity":"web-client-123"}',
        is_console=False,
        console_user_id="traveler",
    )
    assert identity.user_id == "maya-chen"
    assert identity.participant_identity == "web-client-123"


def test_room_participant_defaults_to_exact_owner_identity() -> None:
    identity = resolve_identity(
        '{"user_id":"maya-chen"}', is_console=False, console_user_id="traveler"
    )
    assert identity.participant_identity == "maya-chen"


@pytest.mark.parametrize(
    "metadata",
    [
        "",
        "{}",
        "[]",
        "null",
        "not-json",
        '{"user_id":"Maya Chen"}',
        '{"user_id":1}',
        '{"user_id":""}',
        '{"user_id":"maya","participant_identity":" "}',
    ],
)
def test_room_never_falls_back_to_shared_owner(metadata: str) -> None:
    with pytest.raises(VoiceConfigurationError, match="dispatch metadata"):
        resolve_identity(metadata, is_console=False, console_user_id="traveler")
