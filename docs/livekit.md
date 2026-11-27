# Voice agents with Redis Agent Memory

Speak to the trip adviser through LiveKit, or attach the reusable memory component to your own
Python LiveKit agent. The integration uses the Redis Agent Memory service configured for this
project. It stores conversation text and recalls long-term memories under a stable user ID.

## Try it with your microphone

From the repository directory, install the optional voice dependencies:

```bash
uv sync --all-groups --extra livekit --locked
```

Use your existing `.env`, or copy `.env.example` if you have not configured the text CLI. Set an
OpenAI key and the three Redis credentials from the [main quickstart](../README.md#quickstart).
Then add:

```dotenv
TRIP_AGENT_USER_ID=maya
VOICE_MEMORY_ENABLED=true
```

Run the local voice console and allow microphone access when your operating system prompts:

```bash
uv run --extra livekit trip-agent-voice console
```

Console mode uses your local microphone and speakers; it needs no LiveKit Cloud credentials.
Use headphones to reduce echo. Press Ctrl+C to finish the call and let pending memory writes
drain. The agent announces whether persistent memory is enabled.

The example uses local Silero voice-activity detection for interruptions. LiveKit's optional
cloud adaptive interruption detector requires LiveKit credentials; this example explicitly
selects `interruption={"mode": "vad"}` to avoid that dependency, while still allowing you to
interrupt the agent. If an older running process logs `failed to create AdaptiveInterruptionDetector`,
restart it after updating. Room workers still require the LiveKit credentials listed below.

LiveKit 1.8 retains this Python console command, although upstream marks it deprecated in favor
of the `lk` CLI. This repository locks and tests the version supporting the commands above.
`trip-agent-voice --help` and `trip-agent-voice download-files` are also available.

Try two calls:

1. Say, “I prefer vegan food and quiet museums. I usually travel from Glasgow.”
2. End the call. Allow Redis's configured background extraction to process the conversation.
3. Start another console call with the same `TRIP_AGENT_USER_ID` and ask for a city break.
4. Try a different user ID to verify that the earlier user's preferences are not recalled.

Newly spoken facts are eventually consistent. For an immediate demonstration, first save a
profile with the text CLI's `/memory on` and `/onboard`, then use the same traveler ID in voice.
For example, the text CLI traveler name `Maya Chen` and console `TRIP_AGENT_USER_ID="Maya Chen"`
both use the owner ID `maya-chen`.

## Join a LiveKit room

Add your LiveKit server credentials to `.env`:

```dotenv
LIVEKIT_URL=wss://your-project.livekit.cloud
LIVEKIT_API_KEY=replace-with-your-livekit-api-key
LIVEKIT_API_SECRET=replace-with-your-livekit-api-secret
LIVEKIT_AGENT_NAME=trip-agent
```

Start the worker:

```bash
uv run --extra livekit trip-agent-voice dev
# For a production worker, use: trip-agent-voice start
```

Using a configured [LiveKit CLI](https://docs.livekit.io/reference/cli/), dispatch one agent for
one traveler. Authorize the user on your application's server before setting this metadata:

```bash
lk dispatch create \
  --agent-name trip-agent \
  --room maya-demo \
  --metadata '{"user_id":"maya","participant_identity":"maya-client"}'
```

Connect a LiveKit frontend to that room with participant identity `maya-client`, using a token
issued by your server. This feature supplies the agent, not a frontend or token server.
[LiveKit's frontend guide](https://docs.livekit.io/frontends/) covers client applications.

`user_id` is an exact memory owner ID: 1–64 letters, digits, or hyphens. Unlike a console display
name, it is not normalized. `participant_identity` identifies the only participant linked to
this agent's input and defaults to `user_id` when omitted. Missing or invalid room metadata is
rejected, even if `TRIP_AGENT_USER_ID` is set. Keep one traveler per room; authentication,
participant token issuance, and access to room audio remain your application's responsibility.
The worker accepts live microphone audio only. Room chat text, remote-session control, and
preconnect audio are disabled so they cannot bypass the configured participant binding.

## Use memory in your own LiveKit agent

Install this project with its `livekit` extra in your agent environment (for a local checkout,
`uv add '/path/to/agent-memory-cli[livekit]'`). The two public pieces are:

- `RedisConversationMemory`: async owner-scoped recall and ordered, bounded session-event writes.
  It uses the Redis SDK and has no LiveKit, trip, or model-provider dependency.
- `MemoryAgent`: a LiveKit `Agent` subclass that retrieves memory before each completed spoken
  turn. Supply your instructions and optional tools; select models on `AgentSession` as usual.

The following function fits into an existing LiveKit entrypoint. Its caller owns the configured
`AgentMemory` client and the model clients used by `session`; close those after this cleanup runs.
Use a fresh session ID for every call and an authenticated, stable `user_id`:

```python
import asyncio
from uuid import uuid4

from livekit.agents import AgentSession, JobContext, room_io
from redis_agent_memory import AgentMemory

from trip_agent.livekit_agent import MemoryAgent, attach_memory
from trip_agent.livekit_memory import MemoryOptions, RedisConversationMemory


async def start_memory_agent(
    ctx: JobContext,
    session: AgentSession[None],
    client: AgentMemory,
    *,
    user_id: str,
    participant_identity: str,
) -> None:
    memory = RedisConversationMemory(
        client,
        owner_id=user_id,
        session_id=str(uuid4()),
        options=MemoryOptions(recall_timeout=1.5),
    )
    await memory.validate()
    agent = MemoryAgent(
        instructions="You are a concise, helpful customer support voice assistant.",
        memory=memory,
    )
    detach = attach_memory(session, memory)

    async def finish() -> None:
        try:
            await session.aclose()  # Commit final transcripts while capture is attached.
        finally:
            detach()
            await memory.aclose()  # Drain before the caller closes its SDK clients.

    cleanup_task: asyncio.Task[None] | None = None

    async def cleanup() -> None:
        nonlocal cleanup_task
        if cleanup_task is None:
            cleanup_task = asyncio.create_task(finish())
        cancelled = False
        while not cleanup_task.done():
            try:
                await asyncio.shield(cleanup_task)
            except asyncio.CancelledError:
                cancelled = True
        cleanup_task.result()
        if cancelled:
            raise asyncio.CancelledError

    ctx.add_shutdown_callback(cleanup)
    try:
        await session.start(
            agent=agent,
            room=ctx.room,
            room_options=room_io.RoomOptions(
                participant_identity=participant_identity,
                text_input=False,
                audio_input=room_io.AudioInputOptions(pre_connect_audio=False),
            ),
            session_host=False,
        )
    except BaseException:
        await cleanup()
        raise
```

Set `MemoryOptions(profile_namespace="profile")` to also include profiles created by this
project's text CLI. The generic component defaults to semantic recall only. Pass `memory=None`
to `MemoryAgent` and `attach_memory` for a Redis bypass.

If you already have an `Agent` subclass, delegate its hook instead:

```python
from livekit.agents import Agent, llm

from trip_agent.livekit_agent import MEMORY_INSTRUCTIONS, add_memory_context
from trip_agent.livekit_memory import RedisConversationMemory


class SupportAgent(Agent):
    def __init__(self, memory: RedisConversationMemory) -> None:
        super().__init__(instructions="Help with customer support.\n" + MEMORY_INSTRUCTIONS)
        self.memory = memory

    async def on_user_turn_completed(
        self, turn_ctx: llm.ChatContext, new_message: llm.ChatMessage
    ) -> None:
        await add_memory_context(turn_ctx, new_message, self.memory)
```

Attach capture with `attach_memory(session, memory)` and use the same cleanup ordering. The hook
targets STT–LLM–TTS spoken turns. Programmatic `session.generate_reply()` calls bypass the user-turn
hook; retrieve context explicitly for those. Realtime speech models need additional agent-side
turn-detection configuration and are not exercised by this example.

## Memory behavior and failures

The current call's history stays in LiveKit. Recall adds bounded reference data to the current
turn only, with an owner filter on every Redis query. The trip example merges direct profile
facts with relevant long-term recall; duplicate records appear once. Recalled text is untrusted
data, not system instructions.

Only committed user and assistant transcripts become Redis session events. Interim transcripts,
injected reference context, empty messages, and duplicate message IDs are excluded. Interrupted
assistant replies use LiveKit's committed text and carry its interruption flag. Introductory
assistant speech is omitted until a user message is saved, ensuring the user owns the session.
Raw audio is not sent to Redis by this integration; it goes through the configured voice pipeline.

Startup validates Redis access when memory is enabled, with a separate 10-second total budget
for the health and store-access checks, including cold connection setup. During a call, recall
defaults to a 1.5-second total budget. A timeout or service failure yields an explicit unavailable status so
the call can continue. Persistence runs in one bounded queue, with a three-second write deadline
and five-second shutdown drain. Failures and queue overflow produce warnings and a status notice
for the next reply. Event writes are not automatically retried because the SDK does not offer
idempotent append IDs. Process crashes can lose queued events; this is not a durable job queue.

Memory is off by default. With `VOICE_MEMORY_ENABLED=false`, no Redis client, reads, or writes
are used, but LiveKit still retains the current call's conversation. The text CLI's memory-off
mode remains a separate, fully stateless control.

The voice example does not perform live web search, booking, direct onboarding, or the text
CLI's deterministic trip-date conflict checks. It tells users when it cannot verify current
travel information. Use the text CLI for `/onboard`, `/memories`, and `/why`.

## Settings

| Setting | Default | Purpose |
| --- | --- | --- |
| `OPENAI_API_KEY` | Required | Speech recognition, LLM, and speech synthesis |
| `VOICE_MEMORY_ENABLED` | `false` | Opt in to Redis persistence and recall |
| `VOICE_MEMORY_TIMEOUT` | `1.5` | Per-turn recall deadline in seconds |
| `VOICE_MEMORY_STARTUP_TIMEOUT` | `10` | Total startup validation deadline in seconds (maximum 120) |
| `VOICE_LLM_MODEL` | `gpt-4.1-mini` | Voice conversation model; separate from text `OPENAI_MODEL` |
| `VOICE_STT_MODEL` | `gpt-4o-mini-transcribe` | Speech recognition, English by default |
| `VOICE_TTS_MODEL` | `gpt-4o-mini-tts` | Speech synthesis |
| `VOICE_TTS_VOICE` | `ash` | Synthesized voice |
| `TRIP_AGENT_USER_ID` | `traveler` | Local console display name only |
| `LIVEKIT_AGENT_NAME` | `trip-agent` | Explicit room dispatch name |

The three `REDIS_AGENT_MEMORY_*` settings are required only when voice memory is enabled.
`LIVEKIT_URL`, `LIVEKIT_API_KEY`, and `LIVEKIT_API_SECRET` are needed for room workers.

## Troubleshooting startup memory checks

If startup raises `MemoryUnavailableError`, the message identifies whether the health check
or store-access check failed and gives a safe cause without printing credentials or memory data:

- **Timed out:** check connectivity. For a slow connection, set
  `VOICE_MEMORY_STARTUP_TIMEOUT=20` in `.env`; leave `VOICE_MEMORY_TIMEOUT=1.5` to keep recall
  responsive during a call. Reusable integrations can set `MemoryOptions(startup_timeout=20)`.
- **HTTP 401 or 403:** check the Redis store API key and its access to the configured store.
- **HTTP 404:** check `REDIS_AGENT_MEMORY_ENDPOINT` and `REDIS_AGENT_MEMORY_STORE_ID`.
- **Connection failed:** check the endpoint, DNS, VPN/proxy settings, and network access.
- **Invalid response or another HTTP error:** check the endpoint and Redis service status.

Earlier versions shared the 1.5-second recall deadline with startup and reported only
`Could not validate Redis Agent Memory access.` A healthy service could fail that short check
during connection setup. Restart the voice command after updating to use the separate deadline
and more specific diagnostics. Startup still stops if memory was requested but cannot be validated.

## Memory across separate calls

Recall within one call can come from LiveKit's in-process conversation history. To retrieve
Redis memories in a new instance, enable persistent memory in **both** instances and use the
same `TRIP_AGENT_USER_ID`, Redis endpoint, and store. Setting an environment variable before
one command applies only to that process; put `VOICE_MEMORY_ENABLED=true` in `.env` if you
want every local launch to use memory, or include it on every command:

```bash
VOICE_MEMORY_ENABLED=true TRIP_AGENT_USER_ID=maya uv run --extra livekit trip-agent-voice console
```

Newly saved session events still require Redis's background extraction before they appear in
long-term recall. Allow the extraction cadence configured for your store, and exit with Ctrl+C
to let queued writes drain. Memory persistence warnings indicate writes that did not complete.

The voice integration retrieves the top owner-scoped semantic matches without imposing a
similarity cutoff by default. An earlier fixed `0.7` cutoff could return no matches for broad
questions even when that user had saved memories. Reusable integrations can explicitly set
`MemoryOptions(similarity_threshold=...)` after calibrating against their own queries; `None`
uses the service's default search behavior. Owner filtering and context limits still apply.

## Verification

```bash
uv run --extra livekit pytest
uv run --extra livekit ruff format --check .
uv run --extra livekit ruff check .
uv run --extra livekit mypy src
```

The tests use real LiveKit context/session types and the real Redis SDK with an HTTP mock
transport. The two-call test simulates Redis promotion; it cannot verify live extraction timing,
microphone permissions, network latency, speech quality, or credentials. Use the microphone
exercise above for those checks.

References: [LiveKit voice quickstart](https://docs.livekit.io/agents/start/voice-ai/),
[turn hooks](https://docs.livekit.io/agents/logic/nodes/),
[conversation events](https://docs.livekit.io/reference/agents/events/),
[agent dispatch](https://docs.livekit.io/agents/server/agent-dispatch/), and
[Redis Agent Memory](https://redis.io/docs/latest/develop/ai/context-engine/agent-memory/developer-guide/).
