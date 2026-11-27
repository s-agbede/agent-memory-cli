# LiveKit Memory Implementation Plan

> **For agentic workers:** Use superpowers:subagent-driven-development for the independent
> memory component and superpowers:test-driven-development for all behavior changes.

**Goal:** Ship an optional runnable LiveKit voice agent and reusable Redis memory integration.

**Architecture:** Keep Redis recall and ordered persistence in a provider-independent component.
Adapt LiveKit turn hooks and committed-message events in a separate module. The runner owns
configuration, identity validation, model setup, and resource lifetime.

**Tech Stack:** Python 3.12, Pydantic, redis-agent-memory 0.2.1, LiveKit Agents 1.x,
OpenAI/Silero LiveKit plugins, uv, pytest, Ruff, mypy.

## Workspace

Work in `.worktrees/livekit-memory` on `codex/livekit-memory`. The six existing modified files
were copied as the baseline; do not commit those unrelated edits. The approved design lives at
`docs/superpowers/specs/2026-09-29-livekit-memory-design.md`.

## 1. Async memory component

- [x] Create `tests/test_livekit_memory.py` with HTTP-transport tests for owner-scoped recall,
  profile merging, timeout/error distinction, ordered persistence, first-user ownership,
  duplicate/empty filtering, queue overflow, bounded shutdown, and client ownership.
- [x] Run the test file and observe missing-feature failures.
- [x] Add `src/trip_agent/livekit_memory.py`. Public contract:

  ```python
  class RedisConversationMemory:
      async def validate(self) -> None: ...
      async def recall(self, text: str) -> RecallResult: ...
      def record(self, event: ConversationEvent) -> bool: ...
      async def aclose(self) -> None: ...
  ```

  Constructor accepts `client: AgentMemory`, keyword-only `owner_id`, `session_id`, and
  `options: MemoryOptions | None`. `ConversationEvent` has `message_id`, `role` (user/assistant),
  `text`, `created_at` (aware datetime), and `interrupted`. `RecallResult` has `text` and
  `available`. `write_error` exposes a fixed, safe persistence-failure description or `None`.
  `MemoryOptions` configures recall/write/shutdown timeouts, queue size, profile namespace,
  recall limit, similarity threshold, and maximum context characters.
- [x] Run targeted pytest, Ruff and strict mypy; review spec compliance then code quality.

## 2. LiveKit hook adapter

- [x] Create `tests/test_livekit_agent.py` using actual LiveKit context/message/session types.
  Test transient recall injection, disabled bypass, warning propagation, role filtering,
  event metadata, listener detach, and an offline two-call flow with a shared Redis HTTP fake.
- [x] Observe failures, then add `src/trip_agent/livekit_agent.py` with `MemoryAgent`,
  `add_memory_context(turn_ctx, new_message, memory)`, and `attach_memory(session, memory)`.
  The latter returns a callback to detach its conversation listener.
- [x] Make tests pass; check no system or retrieved messages are saved as conversation.

## 3. Runnable voice agent

- [x] Create `tests/test_voice.py`: conditional Redis config, secret-safe errors, console
  normalization, strict room metadata, session uniqueness, setup/cleanup failure paths,
  no-network `--help`, and the optional dependency installation error.
- [x] Observe failures, then implement `src/trip_agent/voice.py` and
  `src/trip_agent/voice_cli.py`. The lightweight CLI wrapper emits installation guidance if
  LiveKit is absent. The actual runner uses AgentServer and AgentSession with configurable
  OpenAI STT/LLM/TTS and Silero VAD, fresh UUIDs, validated trusted room metadata, a memory-mode
  greeting, bounded startup memory checks, and shutdown draining before client close.
- [x] Register `trip-agent-voice` in `pyproject.toml`. Resolve the optional dependency extra
  in `uv.lock`. Test with `uv run --extra livekit pytest tests/test_voice.py`.

## 4. Documentation, CI, and verification

- [x] Add `docs/livekit.md` with microphone quickstart, room dispatch metadata, reusable-agent
  and delegation examples, error/consistency semantics, and a manual two-call smoke test.
- [x] Append voice settings to `.env.example`; update README and CONTRIBUTING development
  commands; install the optional extra in CI and ensure the base install remains functional.
- [x] Run `uv run --extra livekit pytest`, `uv run --extra livekit ruff format --check .`,
  `uv run --extra livekit ruff check .`, and `uv run --extra livekit mypy src`.
- [x] Run command-help and package build smoke checks, then obtain independent spec and code
  review. Fix actionable findings and rerun affected verification.
- [x] Deliver exact launch commands, link the quickstart, and explicitly distinguish offline
  tests from a real microphone/Redis call.

## Verification results

Implementation was copied into the main checkout with the original user edits preserved.
The full suite passes with the LiveKit extra: **206 passed, 1 skipped**. Ruff formatting,
lint, strict mypy, command help, package build, and whitespace checks pass. A separate base
installation without LiveKit passes **191 tests, 5 skipped** and the text CLI still works.
Independent spec and code reviews have no outstanding actionable findings.

The two-call memory flow runs offline against the real Redis SDK with an HTTP fake and real
LiveKit context/events. A real microphone, model-provider, and Redis service call has not
been exercised; the guide includes the manual smoke test.
