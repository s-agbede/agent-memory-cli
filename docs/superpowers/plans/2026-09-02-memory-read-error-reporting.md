# Memory Read Error Reporting Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Report which Redis Agent Memory context read failed and include its exception class without exposing raw exception text.

**Architecture:** Keep the existing memory-enabled call order, but give session history, profile retrieval, and semantic recall separate exception boundaries. Tests extend the existing in-memory fake with one injectable error per boundary and verify both the public message and short-circuit behaviour.

**Tech Stack:** Python 3.12, Redis Agent Memory Python SDK, pytest, Ruff, mypy, uv.

---

## File Map

- `tests/test_agent.py`: boundary-specific fake failures and observable error-message tests.
- `src/trip_agent/agent.py`: three explicit Redis read boundaries with safe exception-class output.

### Task 1: Add boundary-specific failing tests

**Files:**
- Modify: `tests/test_agent.py:32-151`
- Modify: `tests/test_agent.py:750-764`

- [ ] **Step 1: Add injectable read errors to `FakeMemory`**

Add `session_lookup_error` and `semantic_lookup_error` constructor arguments and store them. Make
`get_session_memory()` raise the session error after recording its call. In
`search_long_term_memory()`, preserve the existing profile error and raise the semantic error only
on the non-profile, non-trip-plan path:

```python
session_lookup_error: Exception | None = None,
semantic_lookup_error: Exception | None = None,
```

```python
if self.session_lookup_error is not None:
    raise self.session_lookup_error
```

```python
if self.semantic_lookup_error is not None:
    raise self.semantic_lookup_error
```

- [ ] **Step 2: Replace the generic context-load test with three focused tests**

Add these tests with exact messages and call timelines:

```python
def test_reply_identifies_session_history_read_failure() -> None:
    timeline: list[str] = []
    memory = FakeMemory(timeline, session_lookup_error=errors.NoResponseError())
    agent = make_agent(memory, FakeOpenAI(timeline))

    with pytest.raises(
        TripAgentError,
        match=r"Redis Agent Memory session-history read failed \(NoResponseError\)\.",
    ):
        agent.reply(session_id="session-1", user_text="Help me plan")

    assert timeline == ["memory.add_session_event", "memory.get_session_memory"]


def test_reply_identifies_profile_read_failure() -> None:
    timeline: list[str] = []
    memory = FakeMemory(
        timeline,
        profile_lookup_error=httpx.ConnectError("offline"),
    )
    agent = make_agent(memory, FakeOpenAI(timeline))

    with pytest.raises(
        TripAgentError,
        match=r"Redis Agent Memory profile read failed \(ConnectError\)\.",
    ):
        agent.reply(session_id="session-1", user_text="Help me plan")

    assert timeline == [
        "memory.add_session_event",
        "memory.get_session_memory",
        "memory.search_long_term_memory",
    ]


def test_reply_identifies_relevant_memory_search_failure() -> None:
    timeline: list[str] = []
    response = httpx.Response(
        500,
        request=httpx.Request("POST", "https://redis.example/memories/search"),
    )
    memory = FakeMemory(
        timeline,
        semantic_lookup_error=errors.AgentMemoryError(
            "search failed",
            response,
            "search failed",
        ),
    )
    agent = make_agent(memory, FakeOpenAI(timeline))

    with pytest.raises(
        TripAgentError,
        match=r"Redis Agent Memory relevant-memory search failed \(AgentMemoryError\)\.",
    ):
        agent.reply(session_id="session-1", user_text="Help me plan")

    assert timeline == [
        "memory.add_session_event",
        "memory.get_session_memory",
        "memory.search_long_term_memory",
        "memory.search_long_term_memory",
    ]
```

Each test also asserts `openai.responses.calls == []` so no answer is generated after a failed
Redis read.

- [ ] **Step 3: Run the focused tests and confirm RED**

Run:

```bash
uv run pytest -q tests/test_agent.py -k "identifies_session_history or identifies_profile_read or identifies_relevant_memory"
```

Expected: all three tests fail because the current implementation returns the generic context-load
message.

### Task 2: Implement the three error boundaries

**Files:**
- Modify: `src/trip_agent/agent.py:173-181`

- [ ] **Step 1: Split the grouped context-load block**

Replace the grouped `try` with three blocks while keeping the same request order and merge:

```python
try:
    session = self.memory.get_session_memory(session_id=session_id)
except MEMORY_EXCEPTIONS as error:
    raise TripAgentError(
        "Redis Agent Memory session-history read failed "
        f"({type(error).__name__})."
    ) from error

try:
    profile = self.memory.search_long_term_memory(request=self._profile_request(limit=100))
except MEMORY_EXCEPTIONS as error:
    raise TripAgentError(
        f"Redis Agent Memory profile read failed ({type(error).__name__})."
    ) from error

try:
    recalled = self.memory.search_long_term_memory(
        request=self._memory_request(user_text, limit=5)
    )
except MEMORY_EXCEPTIONS as error:
    raise TripAgentError(
        "Redis Agent Memory relevant-memory search failed "
        f"({type(error).__name__})."
    ) from error

memories = _merge_memory_results(profile, recalled)
```

- [ ] **Step 2: Run the focused tests and confirm GREEN**

Run:

```bash
uv run pytest -q tests/test_agent.py -k "identifies_session_history or identifies_profile_read or identifies_relevant_memory"
```

Expected: three tests pass.

- [ ] **Step 3: Run all agent tests**

Run:

```bash
uv run pytest -q tests/test_agent.py
```

Expected: all agent tests pass, including the unchanged successful context-load timeline.

- [ ] **Step 4: Commit the behavioural change**

```bash
git add tests/test_agent.py src/trip_agent/agent.py
git commit -m "fix: identify failing memory reads"
```

### Task 3: Verify the repository

**Files:**
- No source changes expected.

- [ ] **Step 1: Run the complete verification suite**

Run:

```bash
uv run pytest
uv run ruff format --check .
uv run ruff check .
uv run mypy src
```

Expected: every command exits zero.

- [ ] **Step 2: Inspect scope and cleanliness**

Run:

```bash
git diff --check
git status --short
```

Expected: no whitespace errors and no uncommitted files after the implementation commit.
