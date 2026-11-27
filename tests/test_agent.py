"""Tests for direct Redis and OpenAI turn coordination."""

from dataclasses import dataclass
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import cast
from uuid import NAMESPACE_URL, uuid5

import httpx
import pytest
from openai import OpenAI, OpenAIError
from redis_agent_memory import AgentMemory, errors, models

from trip_agent.agent import (
    AssistantMemoryWarning,
    MemoryView,
    ProfileFact,
    ProfileSaveResult,
    TripAgent,
    TripAgentError,
)


@dataclass(frozen=True, slots=True)
class Call:
    """A recorded fake-client call."""

    name: str
    kwargs: dict[str, object]


class FakeMemory:
    """Small stateful fake shaped like the Redis Agent Memory SDK."""

    def __init__(
        self,
        timeline: list[str],
        fail_add_number: int | None = None,
        fail_profile_write: bool = False,
        profile_errors: int = 0,
        trip_plans: list[object] | None = None,
        profile_exists: bool = False,
        profile_items: list[object] | None = None,
        semantic_items: list[object] | None = None,
        fail_profile_update_ids: set[str] | None = None,
        fail_profile_lookup: bool = False,
        unaccounted_profile_categories: set[str] | None = None,
        profile_error_categories: set[str] | None = None,
        profile_lookup_error: Exception | None = None,
        profile_write_error: Exception | None = None,
        profile_update_errors: dict[str, Exception] | None = None,
        missing_profile_read_ids: set[str] | None = None,
        profile_read_overrides: dict[str, object] | None = None,
        trip_write_result: object | None = None,
        trip_write_error: Exception | None = None,
        trip_plan_lookup_error: Exception | None = None,
        add_errors: dict[int, Exception] | None = None,
        health_error: Exception | None = None,
        list_sessions_error: Exception | None = None,
    ) -> None:
        self.timeline = timeline
        self.fail_add_number = fail_add_number
        self.fail_profile_write = fail_profile_write
        self.profile_errors = profile_errors
        self.trip_plans = trip_plans or []
        self.profile_exists = profile_exists
        self.profile_items = profile_items
        self.semantic_items = semantic_items
        self.fail_profile_update_ids = fail_profile_update_ids or set()
        self.fail_profile_lookup = fail_profile_lookup
        self.unaccounted_profile_categories = unaccounted_profile_categories or set()
        self.profile_error_categories = profile_error_categories
        self.profile_lookup_error = profile_lookup_error
        self.profile_write_error = profile_write_error
        self.profile_update_errors = profile_update_errors or {}
        self.missing_profile_read_ids = missing_profile_read_ids or set()
        self.profile_read_overrides = profile_read_overrides or {}
        self.long_term_by_id: dict[str, object] = {}
        self.trip_write_result = trip_write_result
        self.trip_write_error = trip_write_error
        self.trip_plan_lookup_error = trip_plan_lookup_error
        self.add_errors = add_errors or {}
        self.health_error = health_error
        self.list_sessions_error = list_sessions_error
        self.add_count = 0
        self.calls: list[Call] = []

    def health(self) -> object:
        self.timeline.append("memory.health")
        if self.health_error is not None:
            raise self.health_error
        return object()

    def list_sessions(self, *, limit: int, include_all: bool) -> object:
        self.timeline.append("memory.list_sessions")
        self.calls.append(Call("list_sessions", {"limit": limit, "include_all": include_all}))
        if self.list_sessions_error is not None:
            raise self.list_sessions_error
        return object()

    def add_session_event(self, **kwargs: object) -> object:
        self.timeline.append("memory.add_session_event")
        self.calls.append(Call("add_session_event", kwargs))
        self.add_count += 1
        error = self.add_errors.get(self.add_count)
        if error is not None:
            raise error
        if self.add_count == self.fail_add_number:
            raise httpx.ConnectError("Redis is unavailable")
        return SimpleNamespace(event_id=f"event-{self.add_count}")

    def get_session_memory(self, **kwargs: object) -> object:
        self.timeline.append("memory.get_session_memory")
        self.calls.append(Call("get_session_memory", kwargs))
        return SimpleNamespace(
            summary=None,
            events=[
                SimpleNamespace(
                    role=models.MessageRole.USER,
                    content=[SimpleNamespace(text="Where should I eat?")],
                )
            ],
        )

    def search_long_term_memory(self, **kwargs: object) -> object:
        self.timeline.append("memory.search_long_term_memory")
        self.calls.append(Call("search_long_term_memory", kwargs))
        request = cast(dict[str, object], kwargs["request"])
        filter_ = cast(dict[str, object], request.get("filter_", {}))
        namespace = cast(dict[str, object], filter_.get("namespace", {}))
        if namespace.get("eq") == "trip-plans":
            if self.trip_plan_lookup_error is not None:
                raise self.trip_plan_lookup_error
            return SimpleNamespace(items=self.trip_plans)
        if namespace.get("eq") == "profile":
            if self.profile_lookup_error is not None:
                raise self.profile_lookup_error
            if self.fail_profile_lookup:
                raise httpx.ConnectError("Redis is unavailable")
            if self.profile_items is not None:
                return SimpleNamespace(items=self.profile_items)
            return SimpleNamespace(
                items=[SimpleNamespace(text="The traveler is vegetarian.")]
                if self.profile_exists
                else []
            )
        return SimpleNamespace(
            items=self.semantic_items
            if self.semantic_items is not None
            else [SimpleNamespace(text="Sam is vegetarian.", memory_type="preference")]
        )

    def bulk_create_long_term_memories(self, **kwargs: object) -> object:
        self.timeline.append("memory.bulk_create_long_term_memories")
        self.calls.append(Call("bulk_create_long_term_memories", kwargs))
        records = cast(list[dict[str, object]], kwargs["memories"])
        if any("trip-plan" in cast(list[str], record["topics"]) for record in records):
            if self.trip_write_error is not None:
                raise self.trip_write_error
            if self.trip_write_result is not None:
                return self.trip_write_result
            return models.BulkCreateLongTermMemoriesResponseContent(
                created=[str(record["id"]) for record in records]
            )
        if self.profile_write_error is not None:
            raise self.profile_write_error
        if self.fail_profile_write:
            raise httpx.ConnectError("Redis is unavailable")
        error_records = (
            [
                record
                for record in records
                if self.profile_error_categories.intersection(cast(list[str], record["topics"]))
            ]
            if self.profile_error_categories is not None
            else records[: self.profile_errors]
        )
        error_ids = {str(record["id"]) for record in error_records}
        created_records = [
            record
            for record in records
            if str(record["id"]) not in error_ids
            if not self.unaccounted_profile_categories.intersection(
                cast(list[str], record["topics"])
            )
        ]
        for record in created_records:
            memory_id = str(record["id"])
            if memory_id not in self.missing_profile_read_ids:
                self.long_term_by_id[memory_id] = SimpleNamespace(**record)
        return SimpleNamespace(
            created=[str(record["id"]) for record in created_records],
            errors=[
                SimpleNamespace(id=str(record["id"]), error="write failed")
                for record in error_records
            ],
        )

    def update_long_term_memory(self, **kwargs: object) -> object:
        self.timeline.append("memory.update_long_term_memory")
        self.calls.append(Call("update_long_term_memory", kwargs))
        error = self.profile_update_errors.get(cast(str, kwargs["memory_id"]))
        if error is not None:
            raise error
        if kwargs["memory_id"] in self.fail_profile_update_ids:
            raise httpx.ConnectError("Redis is unavailable")
        memory_id = cast(str, kwargs["memory_id"])
        if memory_id not in self.missing_profile_read_ids:
            self.long_term_by_id[memory_id] = SimpleNamespace(
                id=memory_id,
                **{key: value for key, value in kwargs.items() if key != "memory_id"},
            )
        return SimpleNamespace()

    def get_long_term_memory(self, **kwargs: object) -> object:
        self.timeline.append("memory.get_long_term_memory")
        self.calls.append(Call("get_long_term_memory", kwargs))
        memory_id = cast(str, kwargs["memory_id"])
        if memory_id in self.profile_read_overrides:
            return self.profile_read_overrides[memory_id]
        if memory_id in self.missing_profile_read_ids:
            return SimpleNamespace()
        return self.long_term_by_id.get(memory_id, SimpleNamespace())


class FakeResponses:
    def __init__(
        self,
        timeline: list[str],
        text: str,
        error: OpenAIError | None = None,
        texts: list[str] | None = None,
    ) -> None:
        self.timeline = timeline
        self.text = text
        self.error = error
        self.texts = texts or []
        self.kwargs: dict[str, object] | None = None
        self.calls: list[dict[str, object]] = []

    def create(self, **kwargs: object) -> object:
        self.timeline.append("openai.responses.create")
        self.kwargs = kwargs
        self.calls.append(kwargs)
        if self.error is not None:
            raise self.error
        text = self.texts.pop(0) if self.texts else self.text
        return SimpleNamespace(output_text=text, output=[])


class FakeOpenAI:
    def __init__(
        self,
        timeline: list[str],
        text: str = "Kyoto has lovely vegetarian options.",
        error: OpenAIError | None = None,
        texts: list[str] | None = None,
    ) -> None:
        self.responses = FakeResponses(timeline, text, error, texts)


def make_agent(
    memory: FakeMemory,
    openai: FakeOpenAI,
) -> TripAgent:
    return TripAgent(
        memory=cast(AgentMemory, memory),
        openai=cast(OpenAI, openai),
        model="gpt-5.6-luna",
        user_id="sam",
    )


def test_reply_stores_user_loads_context_calls_web_search_and_stores_assistant() -> None:
    timeline: list[str] = []
    memory = FakeMemory(timeline)
    openai = FakeOpenAI(timeline)
    agent = make_agent(memory, openai)

    reply = agent.reply(session_id="session-1", user_text="Where should I eat?")

    assert timeline == [
        "memory.add_session_event",
        "memory.get_session_memory",
        "memory.search_long_term_memory",
        "memory.search_long_term_memory",
        "openai.responses.create",
        "memory.add_session_event",
    ]
    assert memory.calls[0].kwargs["session_id"] == "session-1"
    assert memory.calls[0].kwargs["actor_id"] == "sam"
    assert memory.calls[0].kwargs["role"] is models.MessageRole.USER
    profile_request = cast(dict[str, object], memory.calls[2].kwargs["request"])
    assert profile_request == {
        "filter_": {
            "owner_id": {"eq": "sam"},
            "namespace": {"eq": "profile"},
        },
        "limit": 100,
    }
    request = cast(dict[str, object], memory.calls[3].kwargs["request"])
    assert request == {
        "text": "Where should I eat?",
        "filter_": {"owner_id": {"eq": "sam"}},
        "limit": 5,
        "similarity_threshold": 0.7,
    }
    assert openai.responses.kwargs is not None
    assert openai.responses.kwargs["tools"] == [{"type": "web_search"}]
    assert str(openai.responses.kwargs["input"]).count("Where should I eat?") == 1
    assert reply.text == "Kyoto has lovely vegetarian options."
    assert reply.memories == (MemoryView(memory_type="preference", text="Sam is vegetarian."),)
    assert memory.calls[-1].kwargs["role"] is models.MessageRole.ASSISTANT


def test_reply_reuses_the_direct_profile_for_follow_up_turns() -> None:
    timeline: list[str] = []
    memory = FakeMemory(timeline)
    openai = FakeOpenAI(
        timeline,
        texts=["Try Porto.", "Try Copenhagen."],
    )
    agent = make_agent(memory, openai)

    agent.reply(session_id="session-1", user_text="Where should I go?")
    agent.reply(session_id="session-1", user_text="What about a city break?")

    profile_searches = [
        call
        for call in memory.calls
        if call.name == "search_long_term_memory"
        and cast(dict[str, object], call.kwargs["request"]).get("filter_")
        == {
            "owner_id": {"eq": "sam"},
            "namespace": {"eq": "profile"},
        }
    ]
    assert len(profile_searches) == 1


def test_reply_without_memory_calls_only_openai_with_the_current_message() -> None:
    timeline: list[str] = []
    memory = FakeMemory(timeline)
    openai = FakeOpenAI(timeline)
    agent = make_agent(memory, openai)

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
    assert openai.responses.kwargs["tools"] == [{"type": "web_search"}]
    assert reply.memories == ()


def test_validate_memory_checks_service_before_store_access() -> None:
    timeline: list[str] = []
    memory = FakeMemory(timeline)
    agent = make_agent(memory, FakeOpenAI(timeline))

    agent.validate_memory()

    assert timeline == ["memory.health", "memory.list_sessions"]
    assert memory.calls[-1] == Call("list_sessions", {"limit": 1, "include_all": True})


def test_validate_memory_reports_health_failure_without_checking_store() -> None:
    timeline: list[str] = []
    memory = FakeMemory(timeline, health_error=httpx.ConnectError("offline"))
    agent = make_agent(memory, FakeOpenAI(timeline))

    with pytest.raises(TripAgentError, match="connect to Redis Agent Memory"):
        agent.validate_memory()

    assert timeline == ["memory.health"]


def test_validate_memory_reports_store_access_failure() -> None:
    timeline: list[str] = []
    memory = FakeMemory(timeline, list_sessions_error=errors.NoResponseError())
    agent = make_agent(memory, FakeOpenAI(timeline))

    with pytest.raises(TripAgentError, match="validate Redis Agent Memory Store ID"):
        agent.validate_memory()

    assert timeline == ["memory.health", "memory.list_sessions"]


def test_reply_combines_direct_profile_with_semantic_recall_without_duplicates() -> None:
    timeline: list[str] = []
    origin = SimpleNamespace(
        id="profile-origin",
        text="The traveler's usual departure city is Glasgow.",
        memory_type="semantic",
        namespace="profile",
        topics=["direct", "origin"],
    )
    learned = SimpleNamespace(
        id="learned-rail",
        text="The traveler enjoyed a slow rail journey.",
        memory_type="episodic",
    )
    memory = FakeMemory(
        timeline,
        profile_items=[origin],
        semantic_items=[origin, learned],
    )
    openai = FakeOpenAI(timeline, text="Try Ghent from Glasgow.")
    agent = make_agent(memory, openai)

    reply = agent.reply(
        session_id="session-1",
        user_text="I have a holiday in the last week of October. Surprise me.",
    )

    searches = [call for call in memory.calls if call.name == "search_long_term_memory"]
    assert [call.kwargs["request"] for call in searches] == [
        {
            "filter_": {
                "owner_id": {"eq": "sam"},
                "namespace": {"eq": "profile"},
            },
            "limit": 100,
        },
        {
            "text": "I have a holiday in the last week of October. Surprise me.",
            "filter_": {"owner_id": {"eq": "sam"}},
            "limit": 5,
            "similarity_threshold": 0.7,
        },
    ]
    assert openai.responses.kwargs is not None
    model_input = str(openai.responses.kwargs["input"])
    assert model_input.count("usual departure city is Glasgow") == 1
    assert "enjoyed a slow rail journey" in model_input
    instructions = str(openai.responses.kwargs["instructions"])
    assert "Do not ask for details" in instructions
    assert "already present in the supplied memory context" in instructions
    assert "Never assume a" in instructions
    assert "departure city, airport, or country" in instructions
    assert reply.memories == (
        MemoryView(
            memory_type="semantic",
            text="The traveler's usual departure city is Glasgow.",
            source="direct",
        ),
        MemoryView(
            memory_type="episodic",
            text="The traveler enjoyed a slow rail journey.",
        ),
    )


def test_reply_does_not_classify_a_broad_date_reference_as_a_trip_plan() -> None:
    timeline: list[str] = []
    memory = FakeMemory(timeline)
    openai = FakeOpenAI(timeline, text="Try Porto for a historic coastal break.")
    agent = make_agent(memory, openai)

    reply = agent.reply(
        session_id="session-1",
        user_text="I have five days off in September. Where should I go?",
    )

    assert reply.text == "Try Porto for a historic coastal break."
    assert len(openai.responses.calls) == 1
    assert openai.responses.calls[0]["tools"] == [{"type": "web_search"}]
    assert not any(
        call.name == "search_long_term_memory"
        and cast(dict[str, object], call.kwargs["request"]).get("filter_")
        == {
            "owner_id": {"eq": "sam"},
            "namespace": {"eq": "trip-plans"},
        }
        for call in memory.calls
    )


def test_failed_user_event_prevents_openai_call() -> None:
    timeline: list[str] = []
    memory = FakeMemory(timeline, fail_add_number=1)
    agent = make_agent(memory, FakeOpenAI(timeline))

    with pytest.raises(TripAgentError, match="save your message"):
        agent.reply(session_id="session-1", user_text="Help me plan")

    assert timeline == ["memory.add_session_event"]


def test_failed_assistant_event_preserves_generated_reply() -> None:
    timeline: list[str] = []
    memory = FakeMemory(timeline, fail_add_number=2)
    agent = make_agent(memory, FakeOpenAI(timeline, text="Here is your plan."))

    with pytest.raises(AssistantMemoryWarning) as caught:
        agent.reply(session_id="session-1", user_text="Help me plan")

    assert caught.value.reply.text == "Here is your plan."
    assert timeline[-1] == "memory.add_session_event"


def test_no_response_while_storing_user_event_becomes_friendly_agent_error() -> None:
    timeline: list[str] = []
    memory = FakeMemory(timeline, add_errors={1: errors.NoResponseError()})
    agent = make_agent(memory, FakeOpenAI(timeline))

    with pytest.raises(TripAgentError, match="save your message"):
        agent.reply(session_id="session-1", user_text="Help me plan")

    assert timeline == ["memory.add_session_event"]


def test_no_response_while_storing_assistant_event_preserves_generated_reply() -> None:
    timeline: list[str] = []
    memory = FakeMemory(timeline, add_errors={2: errors.NoResponseError()})
    agent = make_agent(memory, FakeOpenAI(timeline, text="Here is your plan."))

    with pytest.raises(AssistantMemoryWarning) as caught:
        agent.reply(session_id="session-1", user_text="Help me plan")

    assert caught.value.reply.text == "Here is your plan."
    assert timeline[-1] == "memory.add_session_event"


def test_reply_flags_a_conflicting_dated_trip_before_generating_an_itinerary() -> None:
    timeline: list[str] = []
    memory = FakeMemory(
        timeline,
        trip_plans=[
            SimpleNamespace(text="[trip-plan] destination=Asia | start=2027-05-01 | end=2027-05-31")
        ],
    )
    openai = FakeOpenAI(
        timeline,
        text=(
            '{"is_trip_plan":true,"destination":"Nigeria",'
            '"start_date":"2027-05-01","end_date":"2027-05-31"}'
        ),
    )
    agent = make_agent(memory, openai)

    reply = agent.reply(
        session_id="session-1",
        user_text="Plan me a trip to Nigeria for the entire month of May 2027.",
    )

    assert "overlaps" in reply.text
    assert "Asia" in reply.text
    assert "Nigeria" in reply.text
    assert len(openai.responses.calls) == 1
    assert "tools" not in openai.responses.calls[0]
    assert "memory.bulk_create_long_term_memories" not in timeline
    trip_plan_request = next(
        cast(dict[str, object], call.kwargs["request"])
        for call in memory.calls
        if call.name == "search_long_term_memory"
        and cast(dict[str, object], call.kwargs["request"])["filter_"]
        == {
            "owner_id": {"eq": "sam"},
            "namespace": {"eq": "trip-plans"},
        }
    )
    assert trip_plan_request == {
        "filter_": {
            "owner_id": {"eq": "sam"},
            "namespace": {"eq": "trip-plans"},
        },
        "limit": 100,
    }


def test_reply_treats_an_exact_existing_trip_plan_as_an_idempotent_retry() -> None:
    timeline: list[str] = []
    memory = FakeMemory(
        timeline,
        trip_plans=[
            SimpleNamespace(text="[trip-plan] destination=asia | start=2027-05-01 | end=2027-05-31")
        ],
    )
    openai = FakeOpenAI(
        timeline,
        texts=[
            (
                '{"is_trip_plan":true,"destination":"Asia",'
                '"start_date":"2027-05-01","end_date":"2027-05-31"}'
            ),
            "Here is your Asia itinerary.",
        ],
    )
    agent = make_agent(memory, openai)

    reply = agent.reply(
        session_id="session-1",
        user_text="Plan me a trip to Asia for the month of May 2027.",
    )

    assert reply.text == "Here is your Asia itinerary."
    assert len(openai.responses.calls) == 2
    assert openai.responses.calls[1]["tools"] == [{"type": "web_search"}]
    assert "memory.bulk_create_long_term_memories" not in timeline
    assert memory.add_count == 2


def test_reply_translates_no_response_while_loading_saved_trip_plans() -> None:
    timeline: list[str] = []
    memory = FakeMemory(timeline, trip_plan_lookup_error=errors.NoResponseError())
    openai = FakeOpenAI(
        timeline,
        text=(
            '{"is_trip_plan":true,"destination":"Asia",'
            '"start_date":"2027-05-01","end_date":"2027-05-31"}'
        ),
    )
    agent = make_agent(memory, openai)

    with pytest.raises(TripAgentError, match="check your saved trip plans"):
        agent.reply(
            session_id="session-1",
            user_text="Plan me a trip to Asia for the month of May 2027.",
        )

    assert len(openai.responses.calls) == 1
    assert timeline[-1] == "memory.search_long_term_memory"
    assert memory.add_count == 1


def test_reply_saves_a_non_conflicting_dated_trip_for_future_checks() -> None:
    timeline: list[str] = []
    memory = FakeMemory(timeline)
    openai = FakeOpenAI(
        timeline,
        texts=[
            (
                '{"is_trip_plan":true,"destination":"Asia",'
                '"start_date":"2027-05-01","end_date":"2027-05-31"}'
            ),
            "Here is your Asia itinerary.",
        ],
    )
    agent = make_agent(memory, openai)

    reply = agent.reply(
        session_id="session-1",
        user_text="Plan me a trip to Asia for the month of May 2027.",
    )

    records = cast(list[dict[str, object]], memory.calls[-2].kwargs["memories"])
    assert reply.text == "Here is your Asia itinerary."
    assert records[0]["id"] == str(uuid5(NAMESPACE_URL, "sam:asia:2027-05-01:2027-05-31"))
    assert records[0]["owner_id"] == "sam"
    assert records[0]["memory_type"] == "episodic"
    assert records[0]["namespace"] == "trip-plans"
    assert records[0]["topics"] == ["direct", "trip-plan"]
    assert records[0]["text"] == "[trip-plan] destination=Asia | start=2027-05-01 | end=2027-05-31"


def test_reply_stops_before_itinerary_when_trip_plan_bulk_result_reports_matching_error() -> None:
    timeline: list[str] = []
    memory_id = str(uuid5(NAMESPACE_URL, "sam:asia:2027-05-01:2027-05-31"))
    memory = FakeMemory(
        timeline,
        trip_write_result=models.BulkCreateLongTermMemoriesResponseContent(
            created=[memory_id],
            errors=[models.BulkOperationError(id=memory_id, error="duplicate write failure")],
        ),
    )
    openai = FakeOpenAI(
        timeline,
        texts=[
            (
                '{"is_trip_plan":true,"destination":"Asia",'
                '"start_date":"2027-05-01","end_date":"2027-05-31"}'
            ),
            "This itinerary must not be generated.",
        ],
    )
    agent = make_agent(memory, openai)

    with pytest.raises(TripAgentError, match="save your future trip plan"):
        agent.reply(
            session_id="session-1",
            user_text="Plan me a trip to Asia for the month of May 2027.",
        )

    assert len(openai.responses.calls) == 1
    assert timeline[-1] == "memory.bulk_create_long_term_memories"
    assert memory.add_count == 1


@pytest.mark.parametrize(
    "trip_write_result",
    [
        models.BulkCreateLongTermMemoriesResponseContent(created=[]),
        models.BulkCreateLongTermMemoriesResponseContent(created=["another-memory-id"], errors=[]),
    ],
)
def test_reply_stops_before_itinerary_when_trip_plan_bulk_result_does_not_account_for_write(
    trip_write_result: models.BulkCreateLongTermMemoriesResponseContent,
) -> None:
    timeline: list[str] = []
    memory = FakeMemory(timeline, trip_write_result=trip_write_result)
    openai = FakeOpenAI(
        timeline,
        texts=[
            (
                '{"is_trip_plan":true,"destination":"Asia",'
                '"start_date":"2027-05-01","end_date":"2027-05-31"}'
            ),
            "This itinerary must not be generated.",
        ],
    )
    agent = make_agent(memory, openai)

    with pytest.raises(TripAgentError, match="save your future trip plan"):
        agent.reply(
            session_id="session-1",
            user_text="Plan me a trip to Asia for the month of May 2027.",
        )

    assert len(openai.responses.calls) == 1
    assert timeline[-1] == "memory.bulk_create_long_term_memories"
    assert memory.add_count == 1


@pytest.mark.parametrize(
    "trip_write_error",
    [
        errors.AgentMemoryError(
            "Redis rejected the write",
            httpx.Response(
                500,
                request=httpx.Request("POST", "https://redis.example/memories"),
            ),
        ),
        errors.NoResponseError(),
        httpx.ConnectError(
            "Redis is unavailable",
            request=httpx.Request("POST", "https://redis.example/memories"),
        ),
    ],
)
def test_reply_stops_before_itinerary_when_trip_plan_write_request_fails(
    trip_write_error: Exception,
) -> None:
    timeline: list[str] = []
    memory = FakeMemory(timeline, trip_write_error=trip_write_error)
    openai = FakeOpenAI(
        timeline,
        texts=[
            (
                '{"is_trip_plan":true,"destination":"Asia",'
                '"start_date":"2027-05-01","end_date":"2027-05-31"}'
            ),
            "This itinerary must not be generated.",
        ],
    )
    agent = make_agent(memory, openai)

    with pytest.raises(TripAgentError, match="save your future trip plan"):
        agent.reply(
            session_id="session-1",
            user_text="Plan me a trip to Asia for the month of May 2027.",
        )

    assert len(openai.responses.calls) == 1
    assert timeline[-1] == "memory.bulk_create_long_term_memories"
    assert memory.add_count == 1


def test_openai_failure_does_not_store_assistant_event() -> None:
    timeline: list[str] = []
    memory = FakeMemory(timeline)
    agent = make_agent(memory, FakeOpenAI(timeline, error=OpenAIError("OpenAI is down")))

    with pytest.raises(TripAgentError, match="OpenAI"):
        agent.reply(session_id="session-1", user_text="Help me plan")

    assert [call.name for call in memory.calls] == [
        "add_session_event",
        "get_session_memory",
        "search_long_term_memory",
        "search_long_term_memory",
    ]


@pytest.mark.parametrize("method_name", ["get_session_memory", "search_long_term_memory"])
def test_reply_translates_no_response_while_loading_context(method_name: str) -> None:
    timeline: list[str] = []
    memory = FakeMemory(timeline)

    def raise_no_response(**kwargs: object) -> object:
        raise errors.NoResponseError()

    setattr(memory, method_name, raise_no_response)
    openai = FakeOpenAI(timeline)
    agent = make_agent(memory, openai)

    with pytest.raises(TripAgentError, match="load your Redis Agent Memory context"):
        agent.reply(session_id="session-1", user_text="Help me plan")

    assert openai.responses.calls == []


def test_search_memories_uses_owner_scoped_semantic_request() -> None:
    timeline: list[str] = []
    memory = FakeMemory(timeline)
    agent = make_agent(memory, FakeOpenAI(timeline))

    rows = agent.search_memories("vegetarian city break", limit=5)

    request = cast(dict[str, object], memory.calls[0].kwargs["request"])
    assert request == {
        "text": "vegetarian city break",
        "filter_": {"owner_id": {"eq": "sam"}},
        "limit": 5,
        "similarity_threshold": 0.7,
    }
    assert [(row.memory_type, row.text) for row in rows] == [("preference", "Sam is vegetarian.")]


def test_browse_memories_uses_owner_scoped_filter_only_request() -> None:
    timeline: list[str] = []
    memory = FakeMemory(timeline)
    agent = make_agent(memory, FakeOpenAI(timeline))

    rows = agent.browse_memories(limit=100)

    request = cast(dict[str, object], memory.calls[0].kwargs["request"])
    assert request == {
        "filter_": {"owner_id": {"eq": "sam"}},
        "limit": 100,
    }
    assert "text" not in request
    assert "similarity_threshold" not in request
    assert [(row.memory_type, row.text) for row in rows] == [("preference", "Sam is vegetarian.")]


def test_browse_memories_translates_no_response() -> None:
    timeline: list[str] = []
    memory = FakeMemory(timeline)

    def raise_no_response(**kwargs: object) -> object:
        raise errors.NoResponseError()

    memory.search_long_term_memory = raise_no_response
    agent = make_agent(memory, FakeOpenAI(timeline))

    with pytest.raises(TripAgentError, match="browse your Redis Agent Memory data"):
        agent.browse_memories()


def test_search_memories_translates_no_response() -> None:
    timeline: list[str] = []
    memory = FakeMemory(timeline)

    def raise_no_response(**kwargs: object) -> object:
        raise errors.NoResponseError()

    memory.search_long_term_memory = raise_no_response
    agent = make_agent(memory, FakeOpenAI(timeline))

    with pytest.raises(TripAgentError, match="search your Redis Agent Memory data"):
        agent.search_memories("vegetarian city break")


def test_has_profile_checks_only_direct_profile_records_for_the_active_owner() -> None:
    timeline: list[str] = []
    memory = FakeMemory(timeline, profile_exists=True)
    agent = make_agent(memory, FakeOpenAI(timeline))

    assert agent.has_profile() is True

    request = cast(dict[str, object], memory.calls[0].kwargs["request"])
    assert request == {
        "filter_": {
            "owner_id": {"eq": "sam"},
            "namespace": {"eq": "profile"},
        },
        "limit": 1,
    }


def test_has_profile_translates_no_response() -> None:
    timeline: list[str] = []
    memory = FakeMemory(timeline, profile_lookup_error=errors.NoResponseError())
    agent = make_agent(memory, FakeOpenAI(timeline))

    with pytest.raises(TripAgentError, match="check your saved travel profile"):
        agent.has_profile()


def test_search_memories_labels_direct_profile_records() -> None:
    timeline: list[str] = []
    memory = FakeMemory(timeline)
    memory.search_long_term_memory = lambda **kwargs: SimpleNamespace(
        items=[
            SimpleNamespace(text="Sam is vegetarian.", memory_type="semantic", namespace="profile")
        ]
    )
    agent = make_agent(memory, FakeOpenAI(timeline))

    rows = agent.search_memories("food preferences")

    assert [(row.source, row.text) for row in rows] == [("direct", "Sam is vegetarian.")]


def test_search_memories_preserves_kind_and_derives_provenance_independently() -> None:
    timeline: list[str] = []
    memory = FakeMemory(timeline)
    memory.search_long_term_memory = lambda **kwargs: SimpleNamespace(
        items=[
            SimpleNamespace(
                text="Vegetarian",
                memory_type="semantic",
                topics=["direct", "dietary"],
            ),
            SimpleNamespace(text="Future trip", memory_type="episodic", namespace="trip-plans"),
            SimpleNamespace(text="Legacy profile", memory_type="semantic", namespace="Profile"),
            SimpleNamespace(text="Legacy trip", memory_type="episodic", namespace="TRIP-PLANS"),
            SimpleNamespace(
                text="Tagged malformed namespace",
                memory_type="semantic",
                topics=["direct"],
                namespace=["profile"],
            ),
            SimpleNamespace(
                text="Malformed namespace",
                memory_type="semantic",
                namespace=["profile"],
            ),
            SimpleNamespace(text="Rail travel", memory_type="message", topics=[]),
            SimpleNamespace(text="Custom", memory_type="custom"),
            SimpleNamespace(text="Untyped", memory_type=""),
            SimpleNamespace(text="Missing type"),
        ]
    )
    agent = make_agent(memory, FakeOpenAI(timeline))

    rows = agent.search_memories("travel details")

    assert [(row.memory_type, row.source, row.text) for row in rows] == [
        ("semantic", "direct", "Vegetarian"),
        ("episodic", "direct", "Future trip"),
        ("semantic", "direct", "Legacy profile"),
        ("episodic", "direct", "Legacy trip"),
        ("semantic", "direct", "Tagged malformed namespace"),
        ("semantic", "learned", "Malformed namespace"),
        ("message", "learned", "Rail travel"),
        ("custom", "learned", "Custom"),
        ("memory", "learned", "Untyped"),
        ("memory", "learned", "Missing type"),
    ]


def test_save_profile_empty_input_returns_empty_categories_without_redis_call() -> None:
    timeline: list[str] = []
    memory = FakeMemory(timeline)
    agent = make_agent(memory, FakeOpenAI(timeline))

    result = agent.save_profile(())

    assert result == ProfileSaveResult(
        created_categories=(), updated_categories=(), failed_categories=()
    )
    assert memory.calls == []


def test_save_profile_rejects_unsupported_categories_before_redis_io() -> None:
    timeline: list[str] = []
    memory = FakeMemory(timeline)
    agent = make_agent(memory, FakeOpenAI(timeline))

    with pytest.raises(TripAgentError, match="Unsupported profile category: activities"):
        agent.save_profile((ProfileFact(category="activities", text="Museums"),))

    assert memory.calls == []


def test_save_profile_rejects_duplicate_categories_before_redis_io() -> None:
    timeline: list[str] = []
    memory = FakeMemory(timeline)
    agent = make_agent(memory, FakeOpenAI(timeline))

    with pytest.raises(TripAgentError, match="Duplicate profile category: dietary"):
        agent.save_profile(
            (
                ProfileFact(category="dietary", text="Vegetarian"),
                ProfileFact(category="dietary", text="No shellfish"),
            )
        )

    assert memory.calls == []


def test_save_profile_looks_up_the_owner_profile_once_with_a_bounded_filter_only_request() -> None:
    timeline: list[str] = []
    memory = FakeMemory(timeline)
    agent = make_agent(memory, FakeOpenAI(timeline))

    result = agent.save_profile(
        (
            ProfileFact(category="dietary", text="Vegetarian"),
            ProfileFact(category="budget", text="Moderate budget"),
        )
    )

    assert timeline == [
        "memory.search_long_term_memory",
        "memory.bulk_create_long_term_memories",
        "memory.get_long_term_memory",
        "memory.get_long_term_memory",
    ]
    assert memory.calls[0].kwargs == {
        "request": {
            "filter_": {
                "owner_id": {"eq": "sam"},
                "namespace": {"eq": "profile"},
            },
            "limit": 100,
        }
    }
    records = cast(list[dict[str, object]], memory.calls[1].kwargs["memories"])
    assert result == ProfileSaveResult(
        created_categories=("dietary", "budget"),
        updated_categories=(),
        failed_categories=(),
    )
    assert [record["text"] for record in records] == ["Vegetarian", "Moderate budget"]
    assert all(record["owner_id"] == "sam" for record in records)
    assert all(record["memory_type"] == "semantic" for record in records)
    assert all(record["namespace"] == "profile" for record in records)
    assert [record["topics"] for record in records] == [
        ["direct", "dietary"],
        ["direct", "budget"],
    ]


def test_save_profile_creates_missing_categories_with_deterministic_ids_in_one_bulk_call() -> None:
    timeline: list[str] = []
    memory = FakeMemory(timeline)
    agent = make_agent(memory, FakeOpenAI(timeline))

    result = agent.save_profile(
        (
            ProfileFact(category="origin", text="London"),
            ProfileFact(category="preferences", text="Quiet places"),
        )
    )

    bulk_calls = [call for call in memory.calls if call.name == "bulk_create_long_term_memories"]
    assert len(bulk_calls) == 1
    records = cast(list[dict[str, object]], bulk_calls[0].kwargs["memories"])
    assert [record["id"] for record in records] == [
        str(uuid5(NAMESPACE_URL, "profile:sam:origin")),
        str(uuid5(NAMESPACE_URL, "profile:sam:preferences")),
    ]
    assert result.created_categories == ("origin", "preferences")


def test_save_profile_updates_an_existing_category_using_its_legacy_random_id() -> None:
    timeline: list[str] = []
    memory = FakeMemory(
        timeline,
        profile_items=[
            SimpleNamespace(
                id="random-legacy-id",
                topics=["direct", "dietary"],
                updated_at=datetime(2026, 1, 2, tzinfo=UTC),
            )
        ],
    )
    agent = make_agent(memory, FakeOpenAI(timeline))

    result = agent.save_profile((ProfileFact(category="dietary", text="No shellfish"),))

    assert result == ProfileSaveResult(
        created_categories=(),
        updated_categories=("dietary",),
        failed_categories=(),
    )
    assert [call.name for call in memory.calls] == [
        "search_long_term_memory",
        "update_long_term_memory",
        "get_long_term_memory",
    ]
    assert memory.calls[1].kwargs == {
        "memory_id": "random-legacy-id",
        "text": "No shellfish",
        "memory_type": "semantic",
        "topics": ["direct", "dietary"],
        "namespace": "profile",
        "owner_id": "sam",
    }


def test_save_profile_updates_the_newest_duplicate_category_record() -> None:
    timeline: list[str] = []
    memory = FakeMemory(
        timeline,
        profile_items=[
            SimpleNamespace(
                id="newest-id",
                topics=["direct", "preferences"],
                updated_at=datetime(2026, 5, 1, tzinfo=UTC),
            ),
            SimpleNamespace(
                id="older-id",
                topics=["direct", "preferences"],
                updated_at=datetime(2025, 5, 1, tzinfo=UTC),
            ),
        ],
    )
    agent = make_agent(memory, FakeOpenAI(timeline))

    agent.save_profile((ProfileFact(category="preferences", text="Quiet places"),))

    update_calls = [call for call in memory.calls if call.name == "update_long_term_memory"]
    assert len(update_calls) == 1
    assert update_calls[0].kwargs["memory_id"] == "newest-id"


def test_save_profile_scans_malformed_multi_category_topics_in_canonical_order() -> None:
    timeline: list[str] = []
    memory = FakeMemory(
        timeline,
        profile_items=[
            SimpleNamespace(
                id="malformed-id",
                topics=["direct", "origin", "preferences"],
                updated_at=datetime(2026, 5, 1, tzinfo=UTC),
            )
        ],
    )
    agent = make_agent(memory, FakeOpenAI(timeline))

    result = agent.save_profile(
        (
            ProfileFact(category="preferences", text="Quiet places"),
            ProfileFact(category="origin", text="London"),
        )
    )

    update_call = next(call for call in memory.calls if call.name == "update_long_term_memory")
    bulk_call = next(call for call in memory.calls if call.name == "bulk_create_long_term_memories")
    created = cast(list[dict[str, object]], bulk_call.kwargs["memories"])
    assert update_call.kwargs["memory_id"] == "malformed-id"
    assert update_call.kwargs["topics"] == ["direct", "preferences"]
    assert [record["topics"] for record in created] == [["direct", "origin"]]
    assert result.updated_categories == ("preferences",)
    assert result.created_categories == ("origin",)


def test_save_profile_uses_stable_first_match_for_missing_or_malformed_timestamps() -> None:
    timeline: list[str] = []
    memory = FakeMemory(
        timeline,
        profile_items=[
            SimpleNamespace(id="dietary-first", topics=["direct", "dietary"]),
            SimpleNamespace(
                id="dietary-second", topics=["direct", "dietary"], updated_at="not-a-date"
            ),
            SimpleNamespace(
                id="budget-first", topics=["direct", "budget"], updated_at="also-not-a-date"
            ),
            SimpleNamespace(id="budget-second", topics=["direct", "budget"]),
        ],
    )
    agent = make_agent(memory, FakeOpenAI(timeline))

    result = agent.save_profile(
        (
            ProfileFact(category="dietary", text="Vegetarian"),
            ProfileFact(category="budget", text="Moderate"),
        )
    )

    update_calls = [call for call in memory.calls if call.name == "update_long_term_memory"]
    assert [call.kwargs["memory_id"] for call in update_calls] == [
        "dietary-first",
        "budget-first",
    ]
    assert result.updated_categories == ("dietary", "budget")


def test_save_profile_reports_mixed_update_and_bulk_failures_in_fact_order() -> None:
    timeline: list[str] = []
    memory = FakeMemory(
        timeline,
        profile_error_categories={"origin"},
        fail_profile_update_ids={"preferences-id"},
        profile_items=[
            SimpleNamespace(
                id="preferences-id",
                topics=["direct", "preferences"],
                updated_at=datetime(2026, 1, 1, tzinfo=UTC),
            ),
            SimpleNamespace(
                id="dietary-id",
                topics=["direct", "dietary"],
                updated_at=datetime(2026, 1, 1, tzinfo=UTC),
            ),
        ],
    )
    agent = make_agent(memory, FakeOpenAI(timeline))

    result = agent.save_profile(
        (
            ProfileFact(category="budget", text="Moderate"),
            ProfileFact(category="preferences", text="Quiet places"),
            ProfileFact(category="origin", text="London"),
            ProfileFact(category="dietary", text="Vegetarian"),
        )
    )

    assert result == ProfileSaveResult(
        created_categories=("budget",),
        updated_categories=("dietary",),
        failed_categories=("preferences", "origin"),
    )
    assert [call.name for call in memory.calls].count("bulk_create_long_term_memories") == 1


def test_save_profile_counts_unaccounted_bulk_creates_as_failed() -> None:
    timeline: list[str] = []
    memory = FakeMemory(timeline, unaccounted_profile_categories={"budget"})
    agent = make_agent(memory, FakeOpenAI(timeline))

    result = agent.save_profile(
        (
            ProfileFact(category="dietary", text="Vegetarian"),
            ProfileFact(category="budget", text="Moderate"),
        )
    )

    assert result == ProfileSaveResult(
        created_categories=("dietary",),
        updated_categories=(),
        failed_categories=("budget",),
    )


def test_save_profile_verifies_acknowledged_creates_and_continues_after_missing_record() -> None:
    timeline: list[str] = []
    dietary_id = str(uuid5(NAMESPACE_URL, "profile:sam:dietary"))
    budget_id = str(uuid5(NAMESPACE_URL, "profile:sam:budget"))
    memory = FakeMemory(timeline, missing_profile_read_ids={dietary_id})
    agent = make_agent(memory, FakeOpenAI(timeline))

    result = agent.save_profile(
        (
            ProfileFact(category="dietary", text="Vegetarian"),
            ProfileFact(category="budget", text="Moderate"),
        )
    )

    assert result == ProfileSaveResult(
        created_categories=("budget",),
        updated_categories=(),
        failed_categories=("dietary",),
    )
    verification_ids = [
        call.kwargs["memory_id"] for call in memory.calls if call.name == "get_long_term_memory"
    ]
    assert verification_ids == [dietary_id, budget_id]


def test_save_profile_rejects_acknowledged_create_with_mismatched_stored_fields() -> None:
    timeline: list[str] = []
    budget_id = str(uuid5(NAMESPACE_URL, "profile:sam:budget"))
    memory = FakeMemory(
        timeline,
        profile_read_overrides={
            budget_id: SimpleNamespace(
                id=budget_id,
                text="Unexpected budget",
                owner_id="sam",
                namespace="profile",
                memory_type="semantic",
                topics=["direct", "budget"],
            )
        },
    )
    agent = make_agent(memory, FakeOpenAI(timeline))

    result = agent.save_profile((ProfileFact(category="budget", text="Moderate"),))

    assert result == ProfileSaveResult(
        created_categories=(),
        updated_categories=(),
        failed_categories=("budget",),
    )


def test_save_profile_verifies_successful_legacy_id_update() -> None:
    timeline: list[str] = []
    memory = FakeMemory(
        timeline,
        missing_profile_read_ids={"legacy-dietary-id"},
        profile_items=[
            SimpleNamespace(
                id="legacy-dietary-id",
                topics=["direct", "dietary"],
                updated_at=datetime(2026, 1, 1, tzinfo=UTC),
            )
        ],
    )
    agent = make_agent(memory, FakeOpenAI(timeline))

    result = agent.save_profile((ProfileFact(category="dietary", text="Vegetarian"),))

    assert result == ProfileSaveResult(
        created_categories=(),
        updated_categories=(),
        failed_categories=("dietary",),
    )
    verification_calls = [call for call in memory.calls if call.name == "get_long_term_memory"]
    assert [call.kwargs["memory_id"] for call in verification_calls] == ["legacy-dietary-id"]


def test_save_profile_does_not_touch_existing_omitted_categories() -> None:
    timeline: list[str] = []
    memory = FakeMemory(
        timeline,
        profile_items=[
            SimpleNamespace(
                id="dietary-id",
                topics=["direct", "dietary"],
                updated_at=datetime(2026, 1, 1, tzinfo=UTC),
            ),
            SimpleNamespace(
                id="budget-id",
                topics=["direct", "budget"],
                updated_at=datetime(2026, 1, 1, tzinfo=UTC),
            ),
        ],
    )
    agent = make_agent(memory, FakeOpenAI(timeline))

    agent.save_profile((ProfileFact(category="dietary", text="Vegetarian"),))

    update_calls = [call for call in memory.calls if call.name == "update_long_term_memory"]
    assert [call.kwargs["memory_id"] for call in update_calls] == ["dietary-id"]
    assert "memory.bulk_create_long_term_memories" not in timeline


def test_rewrite_profile_turns_answers_into_concise_category_preserving_facts() -> None:
    timeline: list[str] = []
    rewritten = (
        '{"preferences":"quiet coastal places with nature",'
        '"dietary":"no strict dietary needs and especially likes chicken"}'
    )
    openai = FakeOpenAI(timeline, text=rewritten)
    agent = make_agent(FakeMemory(timeline), openai)

    facts = agent.rewrite_profile(
        (
            ProfileFact(category="preferences", text="I like coastal and quiet places with nature"),
            ProfileFact(category="dietary", text="No strict needs, but I love chicken"),
        )
    )

    assert facts == (
        ProfileFact(
            category="preferences", text="The traveler prefers quiet coastal places with nature."
        ),
        ProfileFact(
            category="dietary",
            text=(
                "The traveler's food and dietary preferences are: no strict dietary needs "
                "and especially likes chicken."
            ),
        ),
    )
    assert timeline == ["openai.responses.create"]
    assert openai.responses.kwargs is not None
    assert "tools" not in openai.responses.kwargs


def test_rewrite_profile_preserves_departure_and_budget_meaning_with_canonical_wording() -> None:
    timeline: list[str] = []
    openai = FakeOpenAI(
        timeline,
        text=('{"origin":"Glasgow","budget":"£500 per trip, with occasional splurges"}'),
    )
    agent = make_agent(FakeMemory(timeline), openai)

    facts = agent.rewrite_profile(
        (
            ProfileFact(category="origin", text="Glasgow"),
            ProfileFact(category="budget", text="£500 per trip but I can occasionally splurge"),
        )
    )

    assert facts == (
        ProfileFact(category="origin", text="The traveler's usual departure city is Glasgow."),
        ProfileFact(
            category="budget",
            text="The traveler's typical trip budget is £500 per trip, with occasional splurges.",
        ),
    )
    assert openai.responses.kwargs is not None
    instructions = str(openai.responses.kwargs["instructions"])
    assert "usual departure place, not their residence" in instructions


def test_rewrite_profile_rejects_invalid_model_output() -> None:
    timeline: list[str] = []
    agent = make_agent(FakeMemory(timeline), FakeOpenAI(timeline, text="not JSON"))

    with pytest.raises(TripAgentError, match="rewrite your profile answers"):
        agent.rewrite_profile((ProfileFact(category="budget", text="Moderate"),))


def test_save_profile_marks_all_missing_categories_failed_when_bulk_request_fails() -> None:
    timeline: list[str] = []
    agent = make_agent(FakeMemory(timeline, fail_profile_write=True), FakeOpenAI(timeline))

    result = agent.save_profile(
        (
            ProfileFact(category="dietary", text="Vegetarian"),
            ProfileFact(category="budget", text="Moderate"),
        )
    )

    assert result == ProfileSaveResult(
        created_categories=(),
        updated_categories=(),
        failed_categories=("dietary", "budget"),
    )


def test_save_profile_preserves_successful_updates_when_create_batch_fails() -> None:
    timeline: list[str] = []
    memory = FakeMemory(
        timeline,
        fail_profile_write=True,
        profile_items=[
            SimpleNamespace(
                id="dietary-id",
                topics=["direct", "dietary"],
                updated_at=datetime(2026, 1, 1, tzinfo=UTC),
            )
        ],
    )
    agent = make_agent(memory, FakeOpenAI(timeline))

    result = agent.save_profile(
        (
            ProfileFact(category="dietary", text="Vegetarian"),
            ProfileFact(category="budget", text="Moderate"),
        )
    )

    assert result == ProfileSaveResult(
        created_categories=(),
        updated_categories=("dietary",),
        failed_categories=("budget",),
    )


def test_save_profile_reports_lookup_failure_before_any_write() -> None:
    timeline: list[str] = []
    memory = FakeMemory(timeline, fail_profile_lookup=True)
    agent = make_agent(memory, FakeOpenAI(timeline))

    with pytest.raises(TripAgentError, match="load your long-term travel profile"):
        agent.save_profile((ProfileFact(category="dietary", text="Vegetarian"),))

    assert timeline == ["memory.search_long_term_memory"]


def test_save_profile_translates_no_response_profile_lookup_failure() -> None:
    timeline: list[str] = []
    memory = FakeMemory(timeline, profile_lookup_error=errors.NoResponseError())
    agent = make_agent(memory, FakeOpenAI(timeline))

    with pytest.raises(TripAgentError, match="load your long-term travel profile"):
        agent.save_profile((ProfileFact(category="dietary", text="Vegetarian"),))

    assert timeline == ["memory.search_long_term_memory"]


def test_save_profile_marks_no_response_update_failed_and_continues() -> None:
    timeline: list[str] = []
    memory = FakeMemory(
        timeline,
        profile_update_errors={"dietary-id": errors.NoResponseError()},
        profile_items=[
            SimpleNamespace(
                id="dietary-id",
                topics=["direct", "dietary"],
                updated_at=datetime(2026, 1, 1, tzinfo=UTC),
            ),
            SimpleNamespace(
                id="budget-id",
                topics=["direct", "budget"],
                updated_at=datetime(2026, 1, 1, tzinfo=UTC),
            ),
        ],
    )
    agent = make_agent(memory, FakeOpenAI(timeline))

    result = agent.save_profile(
        (
            ProfileFact(category="dietary", text="Vegetarian"),
            ProfileFact(category="budget", text="Moderate"),
        )
    )

    assert result == ProfileSaveResult(
        created_categories=(),
        updated_categories=("budget",),
        failed_categories=("dietary",),
    )
    assert [call.name for call in memory.calls].count("update_long_term_memory") == 2


def test_save_profile_marks_no_response_create_batch_categories_failed() -> None:
    timeline: list[str] = []
    memory = FakeMemory(timeline, profile_write_error=errors.NoResponseError())
    agent = make_agent(memory, FakeOpenAI(timeline))

    result = agent.save_profile(
        (
            ProfileFact(category="preferences", text="Quiet places"),
            ProfileFact(category="origin", text="London"),
        )
    )

    assert result == ProfileSaveResult(
        created_categories=(),
        updated_categories=(),
        failed_categories=("preferences", "origin"),
    )


def test_save_profile_reports_partial_bulk_failure() -> None:
    timeline: list[str] = []
    agent = make_agent(FakeMemory(timeline, profile_errors=1), FakeOpenAI(timeline))

    result = agent.save_profile(
        (
            ProfileFact(category="dietary", text="Vegetarian"),
            ProfileFact(category="budget", text="Moderate budget"),
        )
    )

    assert result == ProfileSaveResult(
        created_categories=("budget",),
        updated_categories=(),
        failed_categories=("dietary",),
    )
