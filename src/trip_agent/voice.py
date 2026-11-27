"""Runnable LiveKit trip adviser; models and clients are owned by each voice job."""

import asyncio
import os
from contextlib import AsyncExitStack
from uuid import uuid4

import httpx
from dotenv import load_dotenv
from livekit.agents import AgentServer, AgentSession, JobContext, TurnHandlingOptions, cli, room_io
from livekit.plugins import openai, silero
from openai import AsyncOpenAI
from redis_agent_memory import AgentMemory

from trip_agent.livekit_agent import MemoryAgent, attach_memory
from trip_agent.livekit_memory import MemoryOptions, RedisConversationMemory
from trip_agent.voice_config import VoiceSettings, load_voice_settings, resolve_identity

# Speech starts only once the first sentence is complete, so a short opening sentence
# reaches the TTS sooner. LiveKit merges sentences under 20 characters into the next one,
# hence "five to eight words" rather than a one-word opener like "Great!".
VOICE_INSTRUCTIONS = """You are a friendly AI trip adviser having a spoken conversation.
Start every reply with one short sentence of about five to eight words, then continue.
Give short, natural replies without Markdown, lists of links, or other visual formatting.
Help with destinations, interests, budget, dietary needs, accessibility, pace, and departure city.
Ask one focused question when a useful detail is missing. Use relevant remembered preferences.
You have no live web search or booking tools. Explain that you cannot verify current prices,
availability, opening hours, or travel requirements; never invent a live lookup or reservation.
Do not ask for passwords, tokens, payment details, or booking confirmation codes."""


async def create_memory(
    settings: VoiceSettings, user_id: str, resources: AsyncExitStack
) -> RedisConversationMemory:
    """Create a fresh session with explicitly owned HTTP clients."""
    endpoint = settings.redis_agent_memory_endpoint
    api_key = settings.redis_agent_memory_api_key
    store_id = settings.redis_agent_memory_store_id
    if endpoint is None or api_key is None or store_id is None:
        raise ValueError("Redis credentials are required when voice memory is enabled")
    sync_client = resources.enter_context(httpx.Client())
    async_client = await resources.enter_async_context(httpx.AsyncClient())
    client = AgentMemory(
        server_url=str(endpoint),
        store_id=store_id,
        api_key=api_key.get_secret_value(),
        client=sync_client,
        async_client=async_client,
    )
    return RedisConversationMemory(
        client,
        owner_id=user_id,
        session_id=str(uuid4()),
        options=MemoryOptions(
            profile_namespace="profile",
            recall_timeout=settings.voice_memory_timeout,
            startup_timeout=settings.voice_memory_startup_timeout,
        ),
    )


async def create_session(settings: VoiceSettings, resources: AsyncExitStack) -> AgentSession[None]:
    """Build the speech pipeline using one shared OpenAI client per call."""
    client = await resources.enter_async_context(
        AsyncOpenAI(api_key=settings.openai_api_key.get_secret_value())
    )
    speech_to_text = openai.STT(client=client, model=settings.voice_stt_model, use_realtime=False)
    resources.push_async_callback(speech_to_text.aclose)
    language_model = openai.LLM(client=client, model=settings.voice_llm_model)
    resources.push_async_callback(language_model.aclose)
    text_to_speech = openai.TTS(
        client=client, model=settings.voice_tts_model, voice=settings.voice_tts_voice
    )
    resources.push_async_callback(text_to_speech.aclose)
    detector = await asyncio.to_thread(silero.VAD.load)
    return AgentSession(
        stt=speech_to_text,
        llm=language_model,
        tts=text_to_speech,
        vad=detector,
        turn_handling=TurnHandlingOptions(
            turn_detection="vad",
            # Keep local console mode independent of LiveKit's cloud inference credentials.
            interruption={"mode": "vad"},
            preemptive_generation={"enabled": False},
        ),
    )


async def run_voice_session(ctx: JobContext, settings: VoiceSettings) -> None:
    """Start one traveler's call and register complete, ordered shutdown cleanup."""
    identity = resolve_identity(
        ctx.job.metadata,
        is_console=ctx.is_fake_job(),
        console_user_id=settings.trip_agent_user_id,
    )
    resources = AsyncExitStack()
    close_task: asyncio.Task[None] | None = None

    async def close() -> None:
        nonlocal close_task
        # Teardown must commit final transcripts before closing their clients,
        # even when shutdown or a startup exception cancels the calling task.
        if close_task is None:
            close_task = asyncio.create_task(resources.aclose())
        cancelled = False
        while not close_task.done():
            try:
                await asyncio.shield(close_task)
            except asyncio.CancelledError:
                cancelled = True
        close_task.result()
        if cancelled:
            raise asyncio.CancelledError

    try:
        memory: RedisConversationMemory | None = None
        if settings.voice_memory_enabled:
            memory = await create_memory(settings, identity.user_id, resources)
            resources.push_async_callback(memory.aclose)
            await memory.validate()
        session = await create_session(settings, resources)
        detach = attach_memory(session, memory)
        resources.callback(detach)
        # Session close commits final transcripts. Detach only after that, then
        # drain Redis before the HTTP clients at the bottom of the stack close.
        resources.push_async_callback(session.aclose)
        ctx.add_shutdown_callback(close)
        mode = "enabled" if memory is not None else "off"
        agent = MemoryAgent(
            instructions=f"{VOICE_INSTRUCTIONS}\nPersistent memory is {mode} for this call.",
            memory=memory,
        )
        # This example accepts the bound participant's live audio only. The
        # SDK's text, remote-session, and preconnect paths have separate identity
        # rules and can bypass both this binding and the spoken-turn recall hook.
        room_options = room_io.RoomOptions(
            text_input=False,
            audio_input=room_io.AudioInputOptions(pre_connect_audio=False),
        )
        if identity.participant_identity is not None:
            room_options.participant_identity = identity.participant_identity
        await session.start(
            agent=agent, room=ctx.room, room_options=room_options, session_host=False
        )
        await session.say(
            f"Hi, I'm your AI trip adviser. Persistent memory is {mode}. "
            "What trip are you thinking about?",
            add_to_chat_ctx=False,
        )
    except BaseException:
        await close()
        raise


async def entrypoint(ctx: JobContext) -> None:
    """LiveKit worker entry point, also importable by LiveKit tooling."""
    await run_voice_session(ctx, load_voice_settings())


def main() -> None:
    """Expose LiveKit's console, dev, start, and download-files commands."""
    load_dotenv(".env")
    os.environ.setdefault("LIVEKIT_AGENT_NAME", "trip-agent")
    server = AgentServer()
    server.rtc_session(entrypoint)
    cli.run_app(server)


if __name__ == "__main__":
    main()
