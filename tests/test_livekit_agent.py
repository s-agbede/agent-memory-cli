"""Exercise the adapter using real LiveKit contexts, messages, and session events."""

import asyncio
from datetime import UTC, datetime
from typing import cast

import pytest

pytest.importorskip("livekit.agents")

from livekit.agents import AgentSession, ConversationItemAddedEvent, llm

from trip_agent.livekit_agent import MemoryAgent, add_memory_context, attach_memory
from trip_agent.livekit_memory import ConversationEvent, RecallResult, RedisConversationMemory


class MemoryStub:
    """Record the boundary calls made by LiveKit, without a network or model."""

    def __init__(self, *, available: bool = True, text: str = "Maya prefers vegan food.") -> None:
        self.queries: list[str] = []
        self.events: list[ConversationEvent] = []
        self.available = available
        self.text = text
        self.write_error: str | None = None

    async def recall(self, text: str) -> RecallResult:
        self.queries.append(text)
        return RecallResult(text=self.text, available=self.available)

    def record(self, event: ConversationEvent) -> bool:
        self.events.append(event)
        return True


def test_agent_injects_recall_into_only_the_current_turn() -> None:
    async def scenario() -> None:
        memory = MemoryStub()
        agent = MemoryAgent(
            instructions="Help plan trips.", memory=cast(RedisConversationMemory, memory)
        )
        turn = agent.chat_ctx.copy()
        message = llm.ChatMessage(role="user", content=["Where should I eat?"])

        await agent.on_user_turn_completed(turn, message)

        assert memory.queries == ["Where should I eat?"]
        assert len(turn.items) == 1
        assert turn.items[0].role == "assistant"
        assert "vegan" in turn.items[0].text_content
        assert len(agent.chat_ctx.items) == 0
        assert "reference" in agent.instructions.lower()
        assert "instructions" in agent.instructions.lower()
        assert not memory.events

    asyncio.run(scenario())


def test_disabled_memory_and_empty_transcripts_do_not_retrieve() -> None:
    async def scenario() -> None:
        memory = MemoryStub()
        context = llm.ChatContext()
        await add_memory_context(context, llm.ChatMessage(role="user", content=["hello"]), None)
        await add_memory_context(
            context,
            llm.ChatMessage(role="user", content=[" "]),
            cast(RedisConversationMemory, memory),
        )
        assert not context.items
        assert not memory.queries

    asyncio.run(scenario())


def test_unavailable_recall_is_distinct_from_empty_memory() -> None:
    async def scenario() -> None:
        message = llm.ChatMessage(role="user", content=["What do you remember?"])
        unavailable = llm.ChatContext()
        await add_memory_context(
            unavailable,
            message,
            cast(RedisConversationMemory, MemoryStub(available=False, text="")),
        )
        assert "unavailable" in unavailable.items[0].text_content.lower()
        empty = llm.ChatContext()
        await add_memory_context(empty, message, cast(RedisConversationMemory, MemoryStub(text="")))
        assert not empty.items

    asyncio.run(scenario())


def test_persistence_failure_is_visible_to_the_next_reply() -> None:
    async def scenario() -> None:
        memory = MemoryStub(text="")
        memory.write_error = "Some conversation messages could not be saved."
        context = llm.ChatContext()
        await add_memory_context(
            context,
            llm.ChatMessage(role="user", content=["Did you save that?"]),
            cast(RedisConversationMemory, memory),
        )
        assert "could not be saved" in context.items[0].text_content

    asyncio.run(scenario())


def test_session_capture_uses_committed_text_and_detaches_cleanly() -> None:
    async def scenario() -> None:
        memory = MemoryStub()
        session = AgentSession()
        detach = attach_memory(session, cast(RedisConversationMemory, memory))
        timestamp = datetime(2026, 9, 29, tzinfo=UTC).timestamp()
        for role, content in [
            ("user", "Vegan please"),
            ("assistant", "Try the vegan"),
            ("system", "instructions"),
            ("user", " "),
        ]:
            item = llm.ChatMessage(
                id=f"msg-{role}-{content}",
                role=role,
                content=[content],
                interrupted=role == "assistant",
                created_at=timestamp,
            )
            session.emit("conversation_item_added", ConversationItemAddedEvent(item=item))
        assert [event.role for event in memory.events] == ["user", "assistant"]
        assert memory.events[1].text == "Try the vegan"
        assert memory.events[1].interrupted is True
        assert memory.events[1].created_at == datetime(2026, 9, 29, tzinfo=UTC)
        assert memory.events[1].message_id == "msg-assistant-Try the vegan"
        detach()
        detach()
        session.emit(
            "conversation_item_added",
            ConversationItemAddedEvent(
                item=llm.ChatMessage(role="user", content=["Should not be captured"])
            ),
        )
        assert len(memory.events) == 2
        attach_memory(session, None)()
        await session.aclose()

    asyncio.run(scenario())
