# Memory Toggle Design

**Status:** Approved in conversation

**Date:** 2026-08-31

## Purpose

Give the Python Glasgow demo a clear control condition: the same travel agent can run as a
stateless LLM or with Redis Agent Memory. The presenter can switch modes live, and memory is off
by default.

## Behaviour

`SessionState` owns a boolean memory mode initialized to `False`. The CLI adds `/memory on`,
`/memory off`, and `/memory`. The status form reports the current mode; the mutation forms report
the resulting mode. Startup and session-reset output also make the mode visible.

With memory off, a normal turn sends only the current user message, the existing system prompt,
and the existing web-search tool to OpenAI. It does not add session events, retrieve session
history, search or browse long-term memory, check trip-plan memory, or write trip plans. The reply
therefore has no Redis-derived memory receipt. The CLI explicitly says that the turn was not read
from or saved to Redis.

With memory on, `TripAgent.reply()` preserves its current behaviour without changing retrieval,
promotion, direct-memory, or trip-plan semantics. Switching memory off does not delete existing
session or long-term data. Switching it on again may retrieve data already stored for the active
traveler and session.

## Commands and Lifecycle

Enabling memory performs the existing Agent Memory health and store-access checks. The state is
changed to on only after both checks succeed. A failed check leaves memory off and prints the
existing actionable connection or Store ID error.

Startup does not contact Redis or automatically offer profile onboarding because memory starts
off. Redis configuration remains required so the same running process can enable memory later.

While memory is off, `/memories`, `/why`, and `/onboard` do not call Redis and tell the user to run
`/memory on`. `/user` still changes the local traveler and starts a fresh session, but it skips the
Redis-backed automatic onboarding check. When memory is on, those commands and `/user` preserve
their existing behaviour. `/new`, `/help`, and `/exit` work in either mode.

## Components

- `src/trip_agent/cli.py` owns the default mode, commands, lifecycle messages, command guards, and
  the mode passed into each reply.
- `src/trip_agent/agent.py` owns the stateless reply path and the Redis availability check while
  retaining the existing memory-enabled path.
- `tests/test_cli.py` covers default-off state, command transitions, guarded commands, lifecycle
  output, and deferred Redis validation.
- `tests/test_agent.py` proves that a memory-off reply makes no Redis calls and that memory-on
  calls preserve the existing order.
- `README.md` documents the toggle and its true-bypass semantics.

## Error Handling

OpenAI failures and empty responses use the existing `TripAgentError` behaviour in both modes.
Redis failures are impossible on a memory-off turn because that path never calls Redis. Enabling
memory reports Redis validation failures without changing the mode. Memory-enabled turn failures
retain the current structured errors and assistant-write warning.

## Testing

Follow red-green-refactor. First add failing tests for observable CLI behaviour and the zero-call
Redis guarantee. Then implement the smallest branch and command changes needed to pass them.
Finally run pytest, Ruff formatting and lint checks, and strict mypy over `src`.

## Demo Flow

1. Start the CLI and point out `Memory: off`.
2. State a preference, then ask a follow-up that depends on it; the stateless LLM cannot retrieve
   the earlier turn.
3. Run `/memory on`, repeat the preference and follow-up, and show that session memory is used.
4. Run `/new` and ask a question that can use the traveler's existing long-term memory, then use
   `/why` to show the Redis records retrieved for the answer.
