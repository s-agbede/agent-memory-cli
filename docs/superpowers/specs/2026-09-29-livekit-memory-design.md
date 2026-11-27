# LiveKit voice with Redis Agent Memory

Status: approved on 2026-09-29. Scope confirmed: runnable voice agent and reusable memory integration.

## Outcome

Users can speak to a Python LiveKit agent, give it preferences, end the call, and have those
preferences recalled on a later call under the same user identity. Developers can attach the
same memory component to their own LiveKit agents without depending on the trip CLI or its
OpenAI Responses orchestration. The trip example also recalls profiles saved by the text CLI.

## Approach

Use a normal LiveKit speech-to-text, language-model, text-to-speech pipeline, with memory
retrieved before the model answers. Reuse the existing OpenAI key through LiveKit's OpenAI
plugin and use Silero voice activity detection. Keep voice dependencies in an optional
`livekit` installation extra. Python, Pydantic settings, uv, and the existing Redis SDK remain
the project conventions.

Alternatives considered:

- Wrapping the synchronous `TripAgent.reply()` inside a voice worker preserves the existing
  travel logic, but couples reuse to travel and saves complete generated replies before the
  framework knows what was actually spoken.
- A direct realtime speech model offers a different voice experience but needs additional
  turn-detection configuration to guarantee retrieval before a response. Start with the
  explicit text pipeline so retrieval and persistence are straightforward to verify.

## Components and public use

- `trip_agent/livekit_memory.py`: a small `RedisConversationMemory` component constructed with
  an injected Redis SDK client, owner ID, session ID, and typed options. Public operations
  retrieve context, accept committed messages for persistence, and flush pending writes.
  It contains no trip prompts or model-provider setup.
- `trip_agent/livekit_agent.py`: a `MemoryAgent` subclass that developers can instantiate with
  their own instructions and memory component. It handles pre-response context injection and
  exposes session attachment for committed conversation events. A documented example shows
  how an existing custom agent can delegate to the component instead of inheriting the class.
- `trip_agent/voice.py`: the runnable trip example, LiveKit server lifecycle, voice-specific
  resource ownership, and session startup. `voice_config.py` holds Pydantic settings and
  identity validation; `voice_cli.py` provides the optional `trip-agent-voice` entry point.
  Support LiveKit's `console`, `dev`, `start`, and model-file download commands.
- `docs/livekit.md`: local microphone quickstart, room dispatch setup, reusable integration
  example, memory behavior, and a two-session demonstration.

Keep provider models configurable. The example uses a concise spoken trip prompt and explicitly
states that it cannot verify current prices or availability. It does not claim parity with the
text CLI's web search, onboarding commands, or deterministic trip-plan conflict checks.

## Identity and memory behavior

The component requires an explicit stable owner ID. Each call gets a fresh UUID session ID.
Console mode uses the configured traveler identity with the existing CLI normalization rule.
Room jobs require a validated owner ID in trusted dispatch metadata; they must never silently
fall back to a shared `traveler` owner. One job serves one traveler. The host application is
responsible for authorizing that identity before dispatch.
Bind room input to the explicitly supplied participant identity (defaulting to the owner ID).
Disable room text, remote-session hosting, and preconnect audio in the voice example because
these SDK paths have separate identity rules and bypass the completed-spoken-turn hook.

Recall always includes an owner filter. Load direct profile records from the existing `profile`
namespace, then merge owner-scoped semantic recall with duplicates removed by record ID.
Profile loading is enabled in the trip example and configurable for other applications.
Use the SDK's async methods. Inject bounded, clearly labelled reference text for the current
turn only; never turn recalled facts into system instructions or persist injected context as
conversation. LiveKit maintains the current call's conversation history.

Persist only committed user and assistant text from `conversation_item_added`, including the
message ID and interruption flag as metadata. Ignore empty text, non-conversation items,
interim transcripts, and repeated message IDs within the call. Store UTC timestamps and the
actual roles. Redis assigns ownership from the first event's actor, so omit introductory
assistant messages until a user event has been stored successfully. After an initial user-write
failure, skip assistant writes until a subsequent user event successfully establishes ownership.

Background Redis promotion supplies long-term memory; newly spoken facts are eventually
consistent. Existing direct onboarding facts are immediately available through profile recall.

Memory is opt-in for the runnable example through `VOICE_MEMORY_ENABLED=true`, shown in the
quickstart. Disabled mode performs no Redis reads or writes and requires no Redis credentials.
LiveKit still retains in-call conversation context in disabled mode. The greeting announces
whether persistent memory is enabled. This voice setting does not change the text CLI's
existing memory toggle behavior.

## Failure handling and lifecycle

Validate required configuration before opening a call. If enabled memory cannot pass a bounded
startup health/store check, report a clear startup error. During a call, bound recall to 1.5
seconds by default and continue without recalled context on timeout or a service error. Log a
clear memory status and make the agent acknowledge unavailable recall when relevant instead of
claiming that no memories exist. Do not log credentials or memory contents in error messages.

Use one bounded FIFO writer per call so audio callbacks do not block and event order is stable.
Each write has a bounded timeout. Report persistence failure and queue overflow explicitly;
never claim a failed write was saved. Do not retry ambiguous event writes automatically: the
installed SDK assigns event IDs on the server and offers no event idempotency parameter.
At shutdown, detach listeners, drain pending events with a fixed timeout, report unsaved events,
cancel outstanding work, and close clients owned by the example. Reusable components do not
close SDK clients supplied by their callers.

## Verification

Write behavior tests before implementation. Use the real installed LiveKit message/context
types and an HTTP mock transport for Redis wherever practical. Verify owner-scoped retrieval,
profile/recall merging, transient context, event roles/order, greeting ownership, interruption
metadata, duplicate suppression, empty transcripts, timeouts, write failures, queue overflow,
shutdown cleanup, memory bypass, and room-identity validation. Add an offline session flow that
simulates two calls using the same stored memory backend and checks that the second call receives
the prior preference. Test the runnable entry point without credentials for `--help`.

Run pytest, Ruff formatting/lint, and strict mypy with the voice extra installed. Keep the base
installation usable without LiveKit. Document a real microphone/Redis two-call smoke test and
distinguish that from offline verification; do not claim live audio was tested without running it.

## Sources and repository baseline

- [LiveKit voice quickstart](https://docs.livekit.io/agents/start/voice-ai/)
- [LiveKit turn hooks](https://docs.livekit.io/agents/logic/nodes/)
- [LiveKit conversation events](https://docs.livekit.io/reference/agents/events/)
- [LiveKit job metadata](https://docs.livekit.io/agents/server/job/)
- [LiveKit OpenAI integration](https://docs.livekit.io/agents/integrations/openai/)
- [Redis Agent Memory developer guide](https://redis.io/docs/latest/develop/ai/context-engine/agent-memory/developer-guide/)
- Installed `redis-agent-memory==0.2.1` source confirms async operations, request/response types,
  server-generated event IDs, and first-event session ownership.
- Baseline on 2026-09-29: 133 tests passed, one optional integration test skipped. Existing
  uncommitted edits in config, agent behavior, tests, README, and `.env.example` belong to the
  current working tree and must be preserved.
