# Memory Read Error Reporting Design

**Status:** Approved in conversation

**Date:** 2026-09-02

## Purpose

Replace the trip agent's generic Redis context-load error with a concise message that identifies
which read failed and includes the SDK exception class. This makes transient failures diagnosable
during the live demo without exposing a traceback or raw service response.

## Behaviour

The memory-enabled reply path keeps its current order:

1. Append the user event.
2. Read session history.
3. Read the direct traveler profile.
4. Search for relevant long-term memory.
5. Generate and save the assistant reply.

Each read has its own `MEMORY_EXCEPTIONS` boundary. A failure stops the turn immediately and raises
one of these messages, where `<ExceptionType>` is `type(error).__name__`:

```text
Redis Agent Memory session-history read failed (<ExceptionType>).
Redis Agent Memory profile read failed (<ExceptionType>).
Redis Agent Memory relevant-memory search failed (<ExceptionType>).
```

Empty session fields, profile results, or semantic-search results remain successful reads. The
change does not add retries, alter Redis calls, expose raw exception text, or change memory-off
behaviour.

## Components

- `src/trip_agent/agent.py` separates the grouped context-load error boundary into three explicit
  boundaries and formats the safe exception-class suffix.
- `tests/test_agent.py` injects an SDK or network exception at each read, verifies the exact public
  message, and proves later reads and OpenAI are not called.
- The CLI needs no change because it already renders `TripAgentError` as plain user-facing output.

## Error and Safety Boundaries

Only the exception class is displayed. Raw exception messages may contain endpoints, response
bodies, or other unsuitable stage output and are deliberately excluded. The original exception
remains attached with `raise ... from error` for traceback-based development diagnostics.

## Testing

Follow red-green-refactor. Add one failing test per boundary, run the focused tests to confirm each
fails against the existing generic message, implement the smallest separate `try` blocks, then run
the complete test, format, lint, and strict type-check suite.
