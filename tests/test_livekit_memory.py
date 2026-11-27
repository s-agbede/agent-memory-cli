"""Behavioral tests for reusable asynchronous Redis conversation memory."""

import asyncio
import json
import weakref
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta, timezone
from typing import Literal
from unittest.mock import AsyncMock

import httpx
import pytest
from pydantic import ValidationError
from redis_agent_memory import AgentMemory

from trip_agent.livekit_memory import (
    ConversationEvent,
    MemoryOptions,
    MemoryUnavailableError,
    RecallResult,
    RedisConversationMemory,
)

Handler = Callable[[httpx.Request], Awaitable[httpx.Response]]
STAMP = datetime(2026, 9, 29, 12, tzinfo=UTC)
SECRET = "private transcript and credential sk-secret"


def event(
    message_id: str,
    role: Literal["user", "assistant"] = "user",
    text: str = "Committed speech",
    *,
    interrupted: bool = False,
) -> ConversationEvent:
    return ConversationEvent(
        message_id=message_id,
        role=role,
        text=text,
        created_at=STAMP,
        interrupted=interrupted,
    )


def memory_row(memory_id: str, text: str, owner: str = "sam") -> dict[str, object]:
    return {
        "id": memory_id,
        "text": text,
        "ownerId": owner,
        "createdAt": STAMP.isoformat(),
        "updatedAt": STAMP.isoformat(),
    }


class MemoryService:
    """An HTTP boundary fake; requests still use SDK validation and serialization."""

    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.searches: list[dict[str, object]] = []
        self.events: list[dict[str, object]] = []
        self.profile: list[dict[str, object]] = []
        self.semantic: list[dict[str, object]] = []
        self.handler: Handler | None = None

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.handler is not None:
            return await self.handler(request)
        return self.respond(request)

    def respond(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == "/health":
            return httpx.Response(200, json={"status": "healthy"})
        if request.url.path.endswith("/search"):
            body = json.loads(request.content)
            self.searches.append(body)
            rows = self.profile if "namespace" in body["filter"] else self.semantic
            rows = [row for row in rows if row["ownerId"] == body["filter"]["ownerId"]["eq"]]
            return httpx.Response(200, json={"items": rows})
        if request.url.path.endswith("/events"):
            body = json.loads(request.content)
            self.events.append(body)
            return httpx.Response(
                201,
                json={"event": {**body, "eventId": "saved", "systemTimestamp": STAMP.isoformat()}},
            )
        return httpx.Response(200, json={"items": [], "total": 0})


@asynccontextmanager
async def client_for(
    service: MemoryService,
) -> AsyncIterator[tuple[AgentMemory, httpx.AsyncClient]]:
    async with httpx.AsyncClient(transport=httpx.MockTransport(service)) as http:
        yield (
            AgentMemory(
                server_url="https://memory.example",
                api_key="test-key",
                store_id="store",
                async_client=http,
                retry_config=None,
            ),
            http,
        )


def test_recall_merges_owner_scoped_profile_first_and_deduplicates() -> None:
    async def run() -> None:
        service = MemoryService()
        service.profile = [memory_row("profile", "Prefers quiet places")]
        service.semantic = [
            memory_row("profile", "Prefers quiet places"),
            memory_row("learned", "Enjoyed Kyoto"),
            memory_row("other", "Other person's private memory", "other"),
        ]
        async with client_for(service) as (client, _):
            memory = RedisConversationMemory(
                client,
                owner_id="sam",
                session_id="call-1",
                options=MemoryOptions(
                    profile_namespace="profile", recall_limit=3, similarity_threshold=0.7
                ),
            )
            result = await memory.recall("Next destination?")
            assert result.available
            assert "reference data" in result.text
            assert result.text.count("Prefers quiet places") == 1
            assert result.text.index("Prefers quiet places") < result.text.index("Enjoyed Kyoto")
            assert "Other person's" not in result.text
            # The searches run concurrently, so only their content is fixed, not arrival order.
            assert sorted(service.searches, key=lambda search: "text" in search) == [
                {
                    "filter": {"ownerId": {"eq": "sam"}, "namespace": {"eq": "profile"}},
                    "limit": 100,
                },
                {
                    "text": "Next destination?",
                    "filter": {"ownerId": {"eq": "sam"}},
                    "limit": 3,
                    "similarityThreshold": 0.7,
                },
            ]
            await memory.aclose()

    asyncio.run(run())


def test_recall_runs_profile_and_semantic_searches_concurrently() -> None:
    """Each search waits until both are in flight, which only concurrent recall satisfies."""

    async def run() -> None:
        service = MemoryService()
        service.profile = [memory_row("profile", "Usually travels from Glasgow")]
        service.semantic = [memory_row("learned", "Enjoys quiet coastal towns")]
        both_in_flight = asyncio.Event()
        in_flight = 0

        async def wait_for_both(request: httpx.Request) -> httpx.Response:
            nonlocal in_flight
            in_flight += 1
            if in_flight == 2:
                both_in_flight.set()
            await both_in_flight.wait()
            return service.respond(request)

        service.handler = wait_for_both
        async with client_for(service) as (client, _):
            memory = RedisConversationMemory(
                client,
                owner_id="sam",
                session_id="call",
                options=MemoryOptions(profile_namespace="profile", recall_timeout=0.5),
            )
            result = await memory.recall("Where next?")
            assert result.available
            assert result.text.index("Glasgow") < result.text.index("coastal")
            await memory.aclose()

    asyncio.run(run())


def test_recall_is_unavailable_when_one_concurrent_search_fails() -> None:
    async def run() -> None:
        service = MemoryService()
        service.profile = [memory_row("profile", "Usually travels from Glasgow")]

        async def fail_semantic(request: httpx.Request) -> httpx.Response:
            if "text" in json.loads(request.content):
                return httpx.Response(503, text=SECRET)
            return service.respond(request)

        service.handler = fail_semantic
        async with client_for(service) as (client, _):
            memory = RedisConversationMemory(
                client,
                owner_id="sam",
                session_id="call",
                options=MemoryOptions(profile_namespace="profile"),
            )
            assert await memory.recall("Where next?") == RecallResult(text="", available=False)
            await memory.aclose()

    asyncio.run(run())


def test_recall_does_not_hide_a_bug_alongside_a_provider_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def run() -> None:
        async with client_for(MemoryService()) as (client, _):
            # Fail both SDK calls in one event-loop turn before either can cancel the other.
            search = AsyncMock(side_effect=[httpx.ConnectError("offline"), TypeError("bad query")])
            monkeypatch.setattr(client, "search_long_term_memory_async", search)
            memory = RedisConversationMemory(
                client,
                owner_id="sam",
                session_id="call",
                options=MemoryOptions(profile_namespace="profile"),
            )
            with pytest.raises(TypeError, match="bad query"):
                await memory.recall("Where next?")
            await memory.aclose()

    asyncio.run(run())


def test_empty_recall_is_available_and_does_not_run_semantic_search() -> None:
    async def run() -> None:
        service = MemoryService()
        async with client_for(service) as (client, _):
            memory = RedisConversationMemory(client, owner_id="sam", session_id="call-1")
            assert await memory.recall("  ") == RecallResult(text="", available=True)
            assert not service.requests
            assert await memory.recall("question") == RecallResult(text="", available=True)
            assert len(service.searches) == 1
            await memory.aclose()
            profile_memory = RedisConversationMemory(
                client,
                owner_id="sam",
                session_id="call-2",
                options=MemoryOptions(profile_namespace="profile"),
            )
            await profile_memory.recall("")
            assert len(service.searches) == 2
            assert "text" not in service.searches[-1]
            await profile_memory.aclose()

    asyncio.run(run())


def test_recall_context_is_bounded() -> None:
    async def run() -> None:
        service = MemoryService()
        service.semantic = [memory_row("large", "x" * 1000)]
        async with client_for(service) as (client, _):
            memory = RedisConversationMemory(
                client,
                owner_id="sam",
                session_id="call",
                options=MemoryOptions(max_context_chars=80),
            )
            result = await memory.recall("question")
            assert result.available
            assert len(result.text) <= 80
            assert "reference data" in result.text
            assert "xxx" in result.text
            await memory.aclose()

    asyncio.run(run())


@pytest.mark.parametrize("failure", ["network", "service", "timeout"])
def test_recall_failures_are_safe_and_distinct_from_no_matches(
    failure: str, caplog: pytest.LogCaptureFixture
) -> None:
    async def run() -> None:
        service = MemoryService()

        async def fail(request: httpx.Request) -> httpx.Response:
            if failure == "network":
                raise httpx.ConnectError(SECRET)
            if failure == "service":
                return httpx.Response(503, text=SECRET)
            await asyncio.Event().wait()
            raise AssertionError("gate unexpectedly opened")

        service.handler = fail
        async with client_for(service) as (client, _):
            memory = RedisConversationMemory(
                client,
                owner_id="sam",
                session_id="call",
                options=MemoryOptions(recall_timeout=0.01),
            )
            result = await memory.recall(SECRET)
            assert result == RecallResult(text="", available=False)
            assert len(service.requests) == 1
            assert "unavailable" in caplog.text.lower()
            assert SECRET not in caplog.text
            await memory.aclose()

    asyncio.run(run())


def test_recall_cancellation_propagates() -> None:
    async def run() -> None:
        service = MemoryService()
        entered = asyncio.Event()

        async def wait(request: httpx.Request) -> httpx.Response:
            entered.set()
            await asyncio.Event().wait()
            raise AssertionError("gate unexpectedly opened")

        service.handler = wait
        async with client_for(service) as (client, _):
            memory = RedisConversationMemory(client, owner_id="sam", session_id="call")
            task = asyncio.create_task(memory.recall("question"))
            await entered.wait()
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            await memory.aclose()

    asyncio.run(run())


def test_validate_checks_health_and_owner_scoped_store_access() -> None:
    async def run() -> None:
        service = MemoryService()
        async with client_for(service) as (client, _):
            memory = RedisConversationMemory(client, owner_id="sam", session_id="call")
            await memory.validate()
            assert [request.url.path for request in service.requests] == [
                "/health",
                "/v1/stores/store/session-memory",
            ]
            assert service.requests[-1].url.params["limit"] == "1"
            assert service.requests[-1].url.params["filterOwnerId"] == "sam"
            await memory.aclose()

    asyncio.run(run())


def test_startup_allows_requests_slower_than_the_turn_recall_budget() -> None:
    async def run() -> None:
        service = MemoryService()

        async def slow(request: httpx.Request) -> httpx.Response:
            await asyncio.sleep(0.03)
            return service.respond(request)

        service.handler = slow
        async with client_for(service) as (client, _):
            memory = RedisConversationMemory(
                client,
                owner_id="sam",
                session_id="call",
                options=MemoryOptions(recall_timeout=0.01),
            )
            await memory.validate()
            # Startup headroom must not increase the latency of conversational recall.
            assert await memory.recall("travel") == RecallResult(text="", available=False)
            await memory.aclose()

    asyncio.run(run())


@pytest.mark.parametrize("failure", ["health", "store", "timeout"])
def test_validate_translates_failures_safely(failure: str) -> None:
    async def run() -> None:
        service = MemoryService()

        async def fail(request: httpx.Request) -> httpx.Response:
            if failure == "timeout":
                await asyncio.Event().wait()
            if failure == "store" and request.url.path == "/health":
                return service.respond(request)
            return httpx.Response(403, text=SECRET)

        service.handler = fail
        async with client_for(service) as (client, _):
            memory = RedisConversationMemory(
                client,
                owner_id="sam",
                session_id="call",
                options=MemoryOptions(startup_timeout=0.01 if failure == "timeout" else 1.0),
            )
            with pytest.raises(MemoryUnavailableError, match="Redis Agent Memory") as error:
                await memory.validate()
            assert SECRET not in str(error.value)
            assert error.value.__suppress_context__
            if failure == "timeout":
                assert "timed out" in str(error.value)
                assert "0.01" in str(error.value)
                assert "startup_timeout" in str(error.value)
            else:
                assert "HTTP 403" in str(error.value)
                assert "API key" in str(error.value)
            assert ("store access" if failure == "store" else "health check") in str(error.value)
            await memory.aclose()

    asyncio.run(run())


@pytest.mark.parametrize("failure", ["network", "response", "http_timeout"])
def test_validation_errors_explain_failure_without_provider_details(failure: str) -> None:
    async def run() -> None:
        service = MemoryService()

        async def fail(request: httpx.Request) -> httpx.Response:
            if failure == "network":
                raise httpx.ConnectError(SECRET, request=request)
            if failure == "http_timeout":
                raise httpx.ReadTimeout(SECRET, request=request)
            return httpx.Response(200, json={"private": SECRET})

        service.handler = fail
        async with client_for(service) as (client, _):
            memory = RedisConversationMemory(client, owner_id="sam", session_id="call")
            with pytest.raises(MemoryUnavailableError) as error:
                await memory.validate()
            message = str(error.value)
            expected = {
                "network": "connection",
                "response": "invalid response",
                "http_timeout": "timed out",
            }
            assert expected[failure] in message
            assert "health check" in message
            assert SECRET not in message
            assert error.value.__suppress_context__
            await memory.aclose()

    asyncio.run(run())


def test_records_fifo_committed_text_metadata_and_utc_and_deduplicates() -> None:
    async def run() -> None:
        service = MemoryService()
        async with client_for(service) as (client, http):
            memory = RedisConversationMemory(client, owner_id="sam", session_id="call-1")
            assert not service.requests
            assert not memory.record(event("blank", text=" \n "))
            memory.record(event("greeting", "assistant", "Hello!"))
            user = event("user-1").model_copy(
                update={"created_at": STAMP.astimezone(timezone(timedelta(hours=2)))}
            )
            assert memory.record(user)
            assert not memory.record(user)
            assert memory.record(event("assistant-1", "assistant", "Partial", interrupted=True))
            assert memory.record(event("user-2", text="Next question"))
            await memory.aclose()
            assert not http.is_closed
            assert [row["actorId"] for row in service.events] == ["sam", "assistant", "sam"]
            assert [row["role"] for row in service.events] == ["USER", "ASSISTANT", "USER"]
            assert all(row["sessionId"] == "call-1" for row in service.events)
            assert service.events[0]["content"] == [{"text": "Committed speech"}]
            assert service.events[0]["createdAt"] in (STAMP.isoformat(), "2026-09-29T12:00:00Z")
            assert service.events[1]["metadata"] == {
                "message_id": "assistant-1",
                "interrupted": True,
            }
            assert memory.write_error is None
            with pytest.raises(RuntimeError, match="closed"):
                memory.record(event("too-late"))
            await memory.aclose()

    asyncio.run(run())


@pytest.mark.parametrize("failure", ["service", "timeout"])
def test_failed_first_user_never_allows_assistant_to_own_session_and_writer_continues(
    failure: str, caplog: pytest.LogCaptureFixture
) -> None:
    async def run() -> None:
        service = MemoryService()
        attempts = 0

        async def fail_first(request: httpx.Request) -> httpx.Response:
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                if failure == "timeout":
                    await asyncio.Event().wait()
                return httpx.Response(503, text=SECRET)
            return service.respond(request)

        service.handler = fail_first
        async with client_for(service) as (client, _):
            memory = RedisConversationMemory(
                client, owner_id="sam", session_id="call", options=MemoryOptions(write_timeout=0.01)
            )
            assert memory.record(event("user-failed", text=SECRET))
            memory.record(event("assistant-skipped", "assistant"))
            assert memory.record(event("user-success"))
            memory.record(event("assistant-success", "assistant"))
            await memory.aclose()
            assert attempts == 3
            assert [row["actorId"] for row in service.events] == ["sam", "assistant"]
            assert memory.write_error is not None
            assert SECRET not in memory.write_error
            assert SECRET not in caplog.text
            assert "persist" in caplog.text.lower()

    asyncio.run(run())


def test_overflow_is_nonblocking_explicit_and_does_not_lose_accepted_messages(
    caplog: pytest.LogCaptureFixture,
) -> None:
    async def run() -> None:
        service = MemoryService()
        entered = asyncio.Event()
        release = asyncio.Event()

        async def gated(request: httpx.Request) -> httpx.Response:
            entered.set()
            await release.wait()
            return service.respond(request)

        service.handler = gated
        async with client_for(service) as (client, _):
            memory = RedisConversationMemory(
                client, owner_id="sam", session_id="call", options=MemoryOptions(queue_size=1)
            )
            assert memory.record(event("inflight"))
            await entered.wait()
            assert memory.record(event("queued"))
            assert not memory.record(event("overflow", text=SECRET))
            assert "full" in caplog.text.lower()
            assert memory.write_error is not None
            release.set()
            await memory.aclose()
            assert len(service.events) == 2
            assert SECRET not in caplog.text

    asyncio.run(run())


@pytest.mark.parametrize("shutdown", ["timeout", "cancel"])
def test_shutdown_is_bounded_cancels_writer_and_reports_unsaved_count(
    shutdown: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    async def run() -> None:
        service = MemoryService()
        entered = asyncio.Event()
        cancelled = asyncio.Event()

        async def gated(request: httpx.Request) -> httpx.Response:
            entered.set()
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()
            raise AssertionError("gate unexpectedly opened")

        service.handler = gated
        async with client_for(service) as (client, http):
            memory = RedisConversationMemory(
                client,
                owner_id="sam",
                session_id="call",
                options=MemoryOptions(shutdown_timeout=0.01),
            )
            assert memory.record(event("inflight", text=SECRET))
            await entered.wait()
            queued = event("queued")
            queued_ref = weakref.ref(queued)
            assert memory.record(queued)
            del queued
            if shutdown == "cancel":
                closing = asyncio.create_task(memory.aclose())
                asyncio.get_running_loop().call_soon(closing.cancel)
                with pytest.raises(asyncio.CancelledError):
                    await closing
            else:
                await memory.aclose()
            assert cancelled.is_set()
            assert "2" in caplog.text
            assert "unsaved" in caplog.text.lower()
            assert SECRET not in caplog.text
            assert memory.write_error is not None
            assert not http.is_closed
            assert not service.events
            assert queued_ref() is None
            await memory.aclose()

    asyncio.run(run())


def test_concurrent_close_callers_both_wait_for_the_writer_to_finish() -> None:
    async def run() -> None:
        service = MemoryService()
        entered = asyncio.Event()
        release = asyncio.Event()

        async def gated(request: httpx.Request) -> httpx.Response:
            entered.set()
            await release.wait()
            return service.respond(request)

        service.handler = gated
        async with client_for(service) as (client, _):
            memory = RedisConversationMemory(client, owner_id="sam", session_id="call")
            memory.record(event("user"))
            await entered.wait()
            first = asyncio.create_task(memory.aclose())
            second = asyncio.create_task(memory.aclose())
            checkpoint = asyncio.Event()
            asyncio.get_running_loop().call_soon(checkpoint.set)
            await checkpoint.wait()
            try:
                assert not first.done()
                assert not second.done()
            finally:
                release.set()
                await asyncio.gather(first, second)
            assert len(service.events) == 1

    asyncio.run(run())


@pytest.mark.parametrize("shutdown", ["drain", "timeout"])
def test_repeated_close_cancellation_waits_for_bounded_cleanup(shutdown: str) -> None:
    async def run() -> None:
        service = MemoryService()
        entered = asyncio.Event()
        release = asyncio.Event()
        writer_finished = asyncio.Event()

        async def gated(request: httpx.Request) -> httpx.Response:
            entered.set()
            try:
                await release.wait()
                return service.respond(request)
            finally:
                writer_finished.set()

        async def checkpoint() -> None:
            ready = asyncio.Event()
            asyncio.get_running_loop().call_soon(ready.set)
            await ready.wait()

        service.handler = gated
        async with client_for(service) as (client, _):
            memory = RedisConversationMemory(
                client,
                owner_id="sam",
                session_id="call",
                options=MemoryOptions(shutdown_timeout=0.05),
            )
            memory.record(event("user"))
            await entered.wait()
            closing = asyncio.create_task(memory.aclose())
            await checkpoint()
            try:
                for _ in range(3):
                    closing.cancel()
                    await checkpoint()
                    assert not closing.done()
                    assert not writer_finished.is_set()
                if shutdown == "drain":
                    release.set()
                with pytest.raises(asyncio.CancelledError):
                    await closing
                assert writer_finished.is_set()
                assert len(service.events) == (1 if shutdown == "drain" else 0)
                assert (memory.write_error is not None) == (shutdown == "timeout")
            finally:
                release.set()
                await asyncio.gather(closing, memory.aclose(), return_exceptions=True)

    asyncio.run(run())


@pytest.mark.parametrize("operation", ["validate", "recall", "write"])
def test_programming_errors_are_not_disguised_as_provider_failures(operation: str) -> None:
    async def run() -> None:
        service = MemoryService()

        async def broken(request: httpx.Request) -> httpx.Response:
            raise TypeError("broken integration")

        service.handler = broken
        async with client_for(service) as (client, _):
            memory = RedisConversationMemory(client, owner_id="sam", session_id="call")
            with pytest.raises(TypeError, match="broken integration"):
                if operation == "validate":
                    await memory.validate()
                elif operation == "recall":
                    await memory.recall("question")
                else:
                    memory.record(event("user"))
                    await memory.aclose()
            if operation != "write":
                await memory.aclose()

    asyncio.run(run())


def test_distinct_sessions_reuse_owner_memory_and_keep_different_owners_isolated() -> None:
    async def run() -> None:
        service = MemoryService()
        service.semantic = [memory_row("sam-fact", "Sam likes trains")]
        async with client_for(service) as (client, _):
            for session_id in ("first-call", "second-call"):
                memory = RedisConversationMemory(client, owner_id="sam", session_id=session_id)
                assert "Sam likes trains" in (await memory.recall("travel")).text
                assert memory.record(event("same-local-id"))
                await memory.aclose()
            other = RedisConversationMemory(client, owner_id="other", session_id="third-call")
            assert await other.recall("travel") == RecallResult(text="", available=True)
            await other.aclose()
            assert [row["sessionId"] for row in service.events] == ["first-call", "second-call"]

    asyncio.run(run())


@pytest.mark.parametrize(
    "values",
    [
        {"recall_timeout": 0},
        {"startup_timeout": 0},
        {"startup_timeout": float("nan")},
        {"write_timeout": -1},
        {"shutdown_timeout": float("inf")},
        {"queue_size": 0},
        {"recall_limit": 0},
        {"recall_limit": 101},
        {"similarity_threshold": -0.1},
        {"similarity_threshold": 1.1},
        {"max_context_chars": 0},
        {"profile_namespace": " "},
    ],
)
def test_memory_options_reject_invalid_bounds(values: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        MemoryOptions.model_validate(values)


def test_events_require_timezone_aware_time_and_are_frozen() -> None:
    with pytest.raises(ValidationError):
        ConversationEvent.model_validate(
            {
                "message_id": "id",
                "role": "user",
                "text": "text",
                "created_at": "2026-09-29T12:00:00",
            }
        )
    with pytest.raises(ValidationError):
        event("id").text = "mutation"
