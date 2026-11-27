"""Voice runner setup and shutdown, with model/network boundaries replaced."""

import asyncio
from contextlib import AsyncExitStack
from types import SimpleNamespace
from typing import cast

import httpx
import pytest

pytest.importorskip("livekit.agents")

from livekit.agents import AgentSession, ConversationItemAddedEvent, JobContext, llm

from trip_agent import voice
from trip_agent.livekit_memory import (
    ConversationEvent,
    MemoryUnavailableError,
    RedisConversationMemory,
)
from trip_agent.voice_config import VoiceSettings


class JobStub:
    def __init__(self, *, console: bool = True, metadata: str = "") -> None:
        self.console = console
        self.job = SimpleNamespace(metadata=metadata)
        self.room = object()
        self.callbacks: list[object] = []

    def is_fake_job(self) -> bool:
        return self.console

    def add_shutdown_callback(self, callback: object) -> None:
        self.callbacks.append(callback)


class SessionStub(AgentSession[None]):
    def __init__(self, timeline: list[str], *, fail_start: bool = False) -> None:
        super().__init__()
        self.timeline = timeline
        self.fail_start = fail_start
        self.start_args: dict[str, object] = {}
        self.greetings: list[tuple[str, bool]] = []

    async def start(self, **kwargs: object) -> None:
        self.timeline.append("session.start")
        self.start_args = kwargs
        if self.fail_start:
            raise RuntimeError("session startup failed")

    async def say(self, text: str, *, add_to_chat_ctx: bool) -> None:
        self.greetings.append((text, add_to_chat_ctx))

    async def aclose(self) -> None:
        self.timeline.append("session.close")
        self.emit(
            "conversation_item_added",
            ConversationItemAddedEvent(
                item=llm.ChatMessage(role="user", content=["Final committed transcript"])
            ),
        )


class MemoryStub:
    def __init__(self, timeline: list[str], *, fail: bool = False) -> None:
        self.timeline = timeline
        self.events: list[ConversationEvent] = []
        self.fail = fail

    async def validate(self) -> None:
        self.timeline.append("memory.validate")
        if self.fail:
            raise RuntimeError("memory unavailable")

    def record(self, event: ConversationEvent) -> bool:
        self.events.append(event)
        return True

    async def aclose(self) -> None:
        self.timeline.append("memory.close")


def setup_runtime(
    monkeypatch: pytest.MonkeyPatch,
    timeline: list[str],
    *,
    fail_start: bool = False,
    fail_memory: bool = False,
) -> tuple[SessionStub, MemoryStub]:
    session = SessionStub(timeline, fail_start=fail_start)
    memory = MemoryStub(timeline, fail=fail_memory)

    async def create_session(
        settings: VoiceSettings, resources: AsyncExitStack
    ) -> AgentSession[None]:
        timeline.append("models.create")
        resources.callback(timeline.append, "models.close")
        return session

    async def create_memory(
        settings: VoiceSettings,
        user_id: str,
        resources: AsyncExitStack,
    ) -> RedisConversationMemory:
        timeline.append(f"memory.create:{user_id}")
        resources.callback(timeline.append, "clients.close")
        return cast(RedisConversationMemory, memory)

    monkeypatch.setattr(voice, "create_session", create_session)
    monkeypatch.setattr(voice, "create_memory", create_memory)
    return session, memory


def settings(*, enabled: bool) -> VoiceSettings:
    return VoiceSettings(
        _env_file=None,
        openai_api_key="test-key",
        trip_agent_user_id="Maya Chen",
        voice_memory_enabled=enabled,
        redis_agent_memory_endpoint="https://example.test",
        redis_agent_memory_store_id="store",
        redis_agent_memory_api_key="test-memory-key",
    )


def test_shutdown_captures_final_transcript_then_drains_before_closing_clients(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def scenario() -> None:
        timeline: list[str] = []
        session, memory = setup_runtime(monkeypatch, timeline)
        job = JobStub()
        await voice.run_voice_session(cast(JobContext, job), settings(enabled=True))
        assert timeline[:3] == ["memory.create:maya-chen", "memory.validate", "models.create"]
        assert "enabled" in session.greetings[0][0]
        assert session.greetings[0][1] is False
        await job.callbacks[0]()
        await job.callbacks[0]()
        assert [event.text for event in memory.events] == ["Final committed transcript"]
        assert timeline[-4:] == ["session.close", "models.close", "memory.close", "clients.close"]
        session.emit(
            "conversation_item_added",
            ConversationItemAddedEvent(item=llm.ChatMessage(role="user", content=["Detached"])),
        )
        assert len(memory.events) == 1

    asyncio.run(scenario())


def test_disabled_runtime_does_not_construct_memory(monkeypatch: pytest.MonkeyPatch) -> None:
    async def scenario() -> None:
        timeline: list[str] = []
        session, memory = setup_runtime(monkeypatch, timeline)
        job = JobStub()
        await voice.run_voice_session(cast(JobContext, job), settings(enabled=False))
        assert not any(entry.startswith("memory") for entry in timeline)
        assert "off" in session.greetings[0][0]
        await job.callbacks[0]()
        assert not memory.events

    asyncio.run(scenario())


@pytest.mark.parametrize("failure", ["memory", "session"])
def test_startup_failure_releases_resources(monkeypatch: pytest.MonkeyPatch, failure: str) -> None:
    async def scenario() -> None:
        timeline: list[str] = []
        setup_runtime(
            monkeypatch, timeline, fail_start=failure == "session", fail_memory=failure == "memory"
        )
        with pytest.raises(RuntimeError):
            await voice.run_voice_session(cast(JobContext, JobStub()), settings(enabled=True))
        assert timeline[-2:] == ["memory.close", "clients.close"]
        if failure == "memory":
            assert "models.create" not in timeline

    asyncio.run(scenario())


def test_room_session_selects_authorized_participant(monkeypatch: pytest.MonkeyPatch) -> None:
    async def scenario() -> None:
        timeline: list[str] = []
        session, _ = setup_runtime(monkeypatch, timeline)
        job = JobStub(console=False, metadata='{"user_id":"maya","participant_identity":"web-42"}')
        await voice.run_voice_session(cast(JobContext, job), settings(enabled=True))
        assert session.start_args["room_options"].participant_identity == "web-42"
        assert timeline[0] == "memory.create:maya"
        await job.callbacks[0]()

    asyncio.run(scenario())


def test_real_pipeline_starts_without_livekit_credentials(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    # Console/dev mode auto-selects cloud adaptive interruptions unless explicitly configured.
    monkeypatch.setenv("LIVEKIT_DEV_MODE", "1")
    for name in (
        "LIVEKIT_API_KEY",
        "LIVEKIT_API_SECRET",
        "LIVEKIT_INFERENCE_API_KEY",
        "LIVEKIT_INFERENCE_API_SECRET",
        "LIVEKIT_INFERENCE_URL",
    ):
        monkeypatch.delenv(name, raising=False)

    async def scenario() -> None:
        # Permit model prewarming against an HTTP fake without using the network.
        http = httpx.AsyncClient(
            transport=httpx.MockTransport(
                lambda request: httpx.Response(200, json={"object": "list", "data": []})
            )
        )
        client = voice.AsyncOpenAI(api_key="test-key", http_client=http)
        monkeypatch.setattr(voice, "AsyncOpenAI", lambda **kwargs: client)
        async with AsyncExitStack() as resources:
            session = await voice.create_session(settings(enabled=False), resources)
            resources.push_async_callback(session.aclose)
            assert session.llm.model == "gpt-4.1-mini"
            assert session.stt.model == "gpt-4o-mini-transcribe"
            assert session.tts.model == "gpt-4o-mini-tts"
            assert session.vad is not None
            await session.start(
                agent=voice.MemoryAgent(instructions="Test agent", memory=None),
                session_host=False,
                record=False,
            )
            assert session.options.interruption["enabled"] is True
            assert "failed to create AdaptiveInterruptionDetector" not in caplog.text

    asyncio.run(scenario())


@pytest.mark.parametrize("startup_timeout", [0.01, 1.0])
def test_runner_applies_separate_memory_startup_timeout(
    monkeypatch: pytest.MonkeyPatch, startup_timeout: float
) -> None:
    async def scenario() -> None:
        async def respond(request: httpx.Request) -> httpx.Response:
            await asyncio.sleep(0.03)
            if request.url.path == "/health":
                return httpx.Response(200, json={"status": "healthy"})
            return httpx.Response(200, json={"items": [], "total": 0})

        client = httpx.AsyncClient(transport=httpx.MockTransport(respond))
        monkeypatch.setattr(voice.httpx, "AsyncClient", lambda: client)
        configured = settings(enabled=True).model_copy(
            update={"voice_memory_timeout": 0.01, "voice_memory_startup_timeout": startup_timeout}
        )
        async with AsyncExitStack() as resources:
            memory = await voice.create_memory(configured, "maya", resources)
            resources.push_async_callback(memory.aclose)
            if startup_timeout == 0.01:
                with pytest.raises(MemoryUnavailableError, match="timed out"):
                    await memory.validate()
            else:
                await memory.validate()
        assert client.is_closed

    asyncio.run(scenario())


def test_room_input_cannot_bypass_the_bound_audio_participant(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def scenario() -> None:
        session, _ = setup_runtime(monkeypatch, [])
        job = JobStub(console=False, metadata='{"user_id":"maya"}')
        await voice.run_voice_session(cast(JobContext, job), settings(enabled=True))
        try:
            options = session.start_args["room_options"]
            assert options.get_text_input_options() is None
            assert options.get_audio_input_options().pre_connect_audio is False
            assert session.start_args["session_host"] is False
        finally:
            await job.callbacks[0]()

    asyncio.run(scenario())


def test_cancelled_shutdown_finishes_session_before_detaching_and_closing_clients(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def scenario() -> None:
        timeline: list[str] = []
        session, memory = setup_runtime(monkeypatch, timeline)
        entered, release = asyncio.Event(), asyncio.Event()
        original_close = session.aclose

        async def slow_close() -> None:
            entered.set()
            await release.wait()
            await original_close()

        monkeypatch.setattr(session, "aclose", slow_close)
        job = JobStub()
        await voice.run_voice_session(cast(JobContext, job), settings(enabled=True))
        closing = asyncio.create_task(job.callbacks[0]())
        await entered.wait()
        for _ in range(3):
            closing.cancel()
            await asyncio.sleep(0)
        try:
            assert "models.close" not in timeline
            assert "memory.close" not in timeline
        finally:
            release.set()
            with pytest.raises(asyncio.CancelledError):
                await closing
        await job.callbacks[0]()
        assert [event.text for event in memory.events] == ["Final committed transcript"]
        assert timeline[-4:] == ["session.close", "models.close", "memory.close", "clients.close"]

    asyncio.run(scenario())
