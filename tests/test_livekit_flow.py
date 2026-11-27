"""Two offline calls through LiveKit hooks and the real Redis SDK HTTP boundary."""

import asyncio
import json
from datetime import UTC, datetime

import httpx
import pytest
from redis_agent_memory import AgentMemory

pytest.importorskip("livekit.agents")

from livekit.agents import AgentSession, ConversationItemAddedEvent, llm

from trip_agent.livekit_agent import MemoryAgent, attach_memory
from trip_agent.livekit_memory import RedisConversationMemory


def test_second_call_recalls_first_call_for_same_owner_only() -> None:
    async def scenario() -> None:
        events: list[dict[str, object]] = []
        promoted: list[dict[str, object]] = []
        stamp = datetime.now(UTC).isoformat()

        def service(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content)
            if request.url.path.endswith("/events"):
                events.append(body)
                if body["role"] == "USER":
                    # Simulate the service's asynchronous promotion between calls.
                    promoted.append(
                        {
                            "id": f"fact-{len(promoted)}",
                            "ownerId": body["actorId"],
                            "text": body["content"][0]["text"],
                            "createdAt": stamp,
                            "updatedAt": stamp,
                        }
                    )
                return httpx.Response(
                    201,
                    json={
                        "event": {
                            **body,
                            "eventId": f"event-{len(events)}",
                            "systemTimestamp": stamp,
                        }
                    },
                )
            assert request.url.path.endswith("/search")
            owner = body["filter"]["ownerId"]["eq"]
            # A broad question can have modest similarity to a specific saved fact.
            # Do not assume Redis returns it through an arbitrary client-side cutoff.
            matches = [fact for fact in promoted if fact["ownerId"] == owner]
            if body.get("similarityThreshold", 0) > 0.2:
                matches = []
            return httpx.Response(200, json={"items": matches})

        with httpx.Client(transport=httpx.MockTransport(service)) as sync_http:
            async with httpx.AsyncClient(transport=httpx.MockTransport(service)) as async_http:
                sdk = AgentMemory(
                    server_url="https://memory.example",
                    store_id="store",
                    api_key="test-key",
                    client=sync_http,
                    async_client=async_http,
                )
                first = RedisConversationMemory(sdk, owner_id="maya", session_id="call-1")
                session = AgentSession()
                detach = attach_memory(session, first)
                agent = MemoryAgent(instructions="Help with trips.", memory=first)
                user = llm.ChatMessage(id="user-1", role="user", content=["I prefer vegan food."])
                turn = agent.chat_ctx.copy()
                await agent.on_user_turn_completed(turn, user)
                assert not turn.items
                session.emit("conversation_item_added", ConversationItemAddedEvent(item=user))
                session.emit(
                    "conversation_item_added",
                    ConversationItemAddedEvent(
                        item=llm.ChatMessage(
                            role="assistant", content=["I'll consider vegan options."]
                        )
                    ),
                )
                await session.aclose()
                detach()
                await first.aclose()
                assert [item["role"] for item in events] == ["USER", "ASSISTANT"]
                assert {item["sessionId"] for item in events} == {"call-1"}

                for owner, expected in [("maya", True), ("someone-else", False)]:
                    memory = RedisConversationMemory(
                        sdk, owner_id=owner, session_id=f"call-{owner}"
                    )
                    agent = MemoryAgent(instructions="Help with trips.", memory=memory)
                    context = agent.chat_ctx.copy()
                    await agent.on_user_turn_completed(
                        context, llm.ChatMessage(role="user", content=["What food would I enjoy?"])
                    )
                    recalled = "\n".join(item.text_content or "" for item in context.items)
                    assert ("vegan" in recalled) is expected
                    assert not agent.chat_ctx.items
                    await memory.aclose()
                assert len(events) == 2  # Recall/reference context is never persisted.

    asyncio.run(scenario())
