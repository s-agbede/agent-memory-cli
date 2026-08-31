# Runtime Memory Toggle Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Add a live `/memory on|off` control that defaults to a true stateless bypass while preserving the existing Redis-backed behaviour when enabled.

**Architecture:** `SessionState` owns the runtime mode and passes it explicitly to each `TripAgent.reply()` call. `TripAgent` branches before any Redis or trip-plan work and uses a shared typed OpenAI response helper for both modes; Redis availability is validated only when the CLI enables memory.

**Tech Stack:** Python 3.12, Typer, Rich, OpenAI Responses API, Redis Agent Memory Python SDK, pytest, Ruff, mypy, uv.

---

## File Map

- `src/trip_agent/agent.py`: typed stateless response path, shared OpenAI call, and deferred Redis validation.
- `src/trip_agent/cli.py`: default-off state, `/memory` command, guards, mode output, and removal of startup Redis reads.
- `tests/test_agent.py`: zero-Redis guarantee, stateless model input, validation success, and validation errors.
- `tests/test_cli.py`: state transitions, guards, mode-aware replies, user switching, lifecycle copy, and deferred startup validation.
- `README.md`: user-facing command and true-bypass explanation.

### Task 1: Add the stateless agent path and deferred Redis validation

**Files:**
- Modify: `tests/test_agent.py`
- Modify: `src/trip_agent/agent.py`

- [ ] **Step 1: Write failing stateless-reply tests**

Extend `FakeMemory` with `health_error`, `list_sessions_error`, `health()`, and
`list_sessions()` test support. Add a test that calls:

```python
reply = agent.reply(
    session_id="session-1",
    user_text="Where should I go?",
    memory_enabled=False,
)

assert timeline == ["openai.responses.create"]
assert openai.responses.kwargs is not None
assert openai.responses.kwargs["input"] == [
    {
        "type": "message",
        "role": "user",
        "content": "Where should I go?",
    }
]
assert reply.memories == ()
```

Add two error-boundary tests:

```python
with pytest.raises(TripAgentError, match="connect to Redis Agent Memory"):
    agent.validate_memory()

with pytest.raises(TripAgentError, match="validate Redis Agent Memory Store ID"):
    agent.validate_memory()
```

The first fake raises from `health()` and must never call `list_sessions()`. The second succeeds at
`health()` and raises from `list_sessions()`.

- [ ] **Step 2: Run the focused tests and confirm RED**

Run:

```bash
uv run pytest -q tests/test_agent.py -k "without_memory or validate_memory"
```

Expected: failures because `reply()` does not accept `memory_enabled` and `validate_memory()` does
not exist.

- [ ] **Step 3: Implement the minimal typed agent branch**

Import `ResponseInputParam`, add a validation method, and make the mode keyword-only while keeping
the existing memory-enabled default for direct callers:

```python
from openai.types.responses.response_input_param import ResponseInputParam

def validate_memory(self) -> None:
    """Confirm that the configured Agent Memory service and store are accessible."""

    try:
        self.memory.health()
    except MEMORY_EXCEPTIONS as error:
        raise TripAgentError(
            "Couldn't connect to Redis Agent Memory. Check "
            "REDIS_AGENT_MEMORY_ENDPOINT and API connectivity."
        ) from error
    try:
        self.memory.list_sessions(limit=1, include_all=True)
    except MEMORY_EXCEPTIONS as error:
        raise TripAgentError(
            "Couldn't validate Redis Agent Memory Store ID. Check "
            "REDIS_AGENT_MEMORY_STORE_ID and API access."
        ) from error

def reply(
    self,
    session_id: str,
    user_text: str,
    *,
    memory_enabled: bool = True,
) -> AgentReply:
    """Generate one turn, optionally using and updating Redis Agent Memory."""

    if not memory_enabled:
        model_input: ResponseInputParam = [
            {"type": "message", "role": "user", "content": user_text}
        ]
        return self._request_reply(model_input, ())
```

Move the existing OpenAI request, empty-response check, citation extraction, and `AgentReply`
construction into:

```python
def _request_reply(
    self,
    model_input: ResponseInputParam,
    memories: tuple[MemoryView, ...],
) -> AgentReply:
    try:
        response = self.openai.responses.create(
            model=self.model,
            instructions=SYSTEM_PROMPT,
            tools=[{"type": "web_search"}],
            input=model_input,
        )
    except OpenAIError as error:
        raise TripAgentError("I couldn't get a response from OpenAI.") from error
    if not response.output_text.strip():
        raise TripAgentError("OpenAI returned an empty response.")
    return AgentReply(
        text=response.output_text,
        citations=extract_citations(response),
        memories=memories,
    )
```

The memory-enabled path calls `_request_reply(build_model_input(session, memories),
_memory_views(memories))` and retains its existing assistant event write.

- [ ] **Step 4: Run agent tests and confirm GREEN**

Run:

```bash
uv run pytest -q tests/test_agent.py
```

Expected: all agent tests pass; the established memory-enabled timeline remains unchanged.

- [ ] **Step 5: Commit the agent boundary**

```bash
git add src/trip_agent/agent.py tests/test_agent.py
git commit -m "feat: add stateless trip agent reply path"
```

### Task 2: Add the default-off CLI toggle and command guards

**Files:**
- Modify: `tests/test_cli.py`
- Modify: `src/trip_agent/cli.py`

- [ ] **Step 1: Write failing state and command tests**

Update the CLI `FakeAgent.reply()` signature to accept `memory_enabled` and record the values. Add
`validate_memory()` support with a call counter and optional `TripAgentError`.

Add tests for these observable behaviours:

```python
state = SessionState.new("sam")
assert state.memory_enabled is False

assert handle_command("/memory", state, cast(TripAgent, agent), console) is True
assert "Memory: off" in output.getvalue()

handle_command("/memory on", state, cast(TripAgent, agent), console)
assert state.memory_enabled is True
assert agent.memory_validation_calls == 1

handle_command("/memory off", state, cast(TripAgent, agent), console)
assert state.memory_enabled is False
assert state.last_retrieved_memories is None
```

Add a failed-enable test proving the state stays off. Add guard tests proving `/memories`, `/why`,
and `/onboard` do not call their fake-agent methods while off and print `Run /memory on`. Add one
memory-off `/user` test proving it switches the local owner without calling `has_profile()`.

- [ ] **Step 2: Run focused CLI tests and confirm RED**

Run:

```bash
uv run pytest -q tests/test_cli.py -k "memory or user_command"
```

Expected: failures because the state field, `/memory` command, validation call, and guards do not
exist.

- [ ] **Step 3: Implement mode state, rendering, toggle, and guards**

Add the defaulted field without changing the reset semantics:

```python
@dataclass(slots=True)
class SessionState:
    session_id: str
    user_id: str
    memory_enabled: bool = False
    last_retrieved_memories: tuple[MemoryView, ...] | None = None
```

Add a Rich-safe renderer and a guard:

```python
def show_memory_status(state: SessionState, console: Console) -> None:
    line = Text("Memory: ")
    line.append("on" if state.memory_enabled else "off", style="green" if state.memory_enabled else "yellow")
    console.print(line)

def require_memory(state: SessionState, console: Console) -> bool:
    if state.memory_enabled:
        return True
    console.print("[yellow]Memory is off. Run /memory on to use Redis Agent Memory.[/yellow]")
    return False
```

Add `/memory [on|off]` to help. In `handle_command()`, make `/memory` report status, enable only
after `agent.validate_memory()` succeeds, disable without deleting Redis data, clear the previous
receipt on mode changes, and report invalid arguments as `Usage: /memory [on|off]`.

Call `require_memory()` before `/memories`, `/why`, and `/onboard`. After `/user` switches the
local user and session, call `offer_profile_onboarding()` only when `state.memory_enabled` is true.
Include the current memory status in `show_session_started()`.

- [ ] **Step 4: Make the REPL pass the mode explicitly**

Change the call and completion copy:

```python
reply = agent.reply(
    state.session_id,
    line,
    memory_enabled=state.memory_enabled,
)
state.last_retrieved_memories = reply.memories if state.memory_enabled else None
show_reply(reply, console)
if state.memory_enabled:
    console.print(
        "[dim]Saved to session memory. Redis evaluates salient details for "
        "background promotion.[/dim]"
    )
else:
    console.print(
        "[dim]Memory is off. This turn was not read from or saved to Redis.[/dim]"
    )
```

Remove the `offer_onboarding` parameter and automatic startup onboarding branch from `run_repl()`.
Update existing memory-command, memory-warning, and user-onboarding tests to construct
`SessionState(..., memory_enabled=True)` when they are testing enabled behaviour.

- [ ] **Step 5: Run CLI tests and confirm GREEN**

Run:

```bash
uv run pytest -q tests/test_cli.py
```

Expected: all CLI tests pass in both modes.

- [ ] **Step 6: Commit the interactive toggle**

```bash
git add src/trip_agent/cli.py tests/test_cli.py
git commit -m "feat: add runtime memory toggle"
```

### Task 3: Defer startup Redis access until memory is enabled

**Files:**
- Modify: `tests/test_cli.py`
- Modify: `src/trip_agent/cli.py`

- [ ] **Step 1: Rewrite the composition-boundary test for zero startup reads**

Change the entrypoint expectation to:

```python
assert memory.health_called is False
assert memory.list_sessions_limits == []
assert memory.list_sessions_include_all == []
assert memory.timeline == ["openai", "prompt", "repl"]
assert started and started[0][0] == "maya"
assert started[0][2] is False
```

Store `(state.user_id, state.session_id, state.memory_enabled)` in `started`. Replace the obsolete
startup health/store failure tests with a parametrized test whose fake contains either error and
which still proves successful startup without calling Redis.

- [ ] **Step 2: Run the entrypoint tests and confirm RED**

Run:

```bash
uv run pytest -q tests/test_cli.py -k "cli_entrypoint"
```

Expected: the composition test fails because `main()` still calls `health()` and `list_sessions()`.

- [ ] **Step 3: Remove eager validation from `main()`**

Construct `AgentMemory`, OpenAI, the user ID, and `TripAgent` as before, but call:

```python
run_repl(
    agent,
    SessionState.new(user_id),
    console,
)
```

Delete the two eager `memory.health()` and `memory.list_sessions()` blocks and do not pass
`offer_onboarding=True`.

- [ ] **Step 4: Run the full CLI tests and confirm GREEN**

Run:

```bash
uv run pytest -q tests/test_cli.py
```

Expected: all CLI tests pass and startup performs no Redis API operation.

- [ ] **Step 5: Commit deferred validation**

```bash
git add src/trip_agent/cli.py tests/test_cli.py
git commit -m "refactor: defer memory validation until enabled"
```

### Task 4: Document and verify the finished demo

**Files:**
- Modify: `README.md`

- [ ] **Step 1: Update user-facing documentation**

Document that startup mode is off, add `/memory [on|off]` to the command table, explain that off
means the current message goes only to the LLM with no Redis reads or writes, and explain that on
restores session and long-term memory. Remove the claim that startup checks Redis and automatically
onboards a new traveler; direct users to `/memory on` and optional `/onboard` instead.

- [ ] **Step 2: Run the complete verification suite**

Run:

```bash
uv run pytest
uv run ruff format --check .
uv run ruff check .
uv run mypy src
```

Expected: every command exits zero.

- [ ] **Step 3: Inspect the final diff for scope and secrets**

Run:

```bash
git diff --check
git status --short
git diff --stat HEAD~3..HEAD
```

Expected: no whitespace errors, only the planned source/tests/docs are changed, and no `.env` or
credential value is present.

- [ ] **Step 4: Commit the documentation**

```bash
git add README.md
git commit -m "docs: explain stateless memory mode"
```
