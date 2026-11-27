"""Reusable, bounded Redis memory for asynchronous conversational agents."""

from __future__ import annotations

import asyncio
import logging
import re
from contextlib import suppress
from datetime import UTC
from typing import Literal

import httpx
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, ValidationError, field_validator
from redis_agent_memory import AgentMemory, errors, models

logger = logging.getLogger(__name__)
_PERSISTENCE_ERROR = "Some conversation events could not be saved to Redis Agent Memory."
_MEMORY_ERRORS = (
    errors.AgentMemoryError,
    errors.NoResponseError,
    httpx.HTTPError,
    ValidationError,
    TimeoutError,
)


class MemoryOptions(BaseModel):
    """Bounds for network work, queued events, and recalled context."""

    model_config = ConfigDict(frozen=True, allow_inf_nan=False)

    recall_timeout: float = Field(default=1.5, gt=0)
    startup_timeout: float = Field(default=10.0, gt=0)
    write_timeout: float = Field(default=3.0, gt=0)
    shutdown_timeout: float = Field(default=5.0, gt=0)
    queue_size: int = Field(default=128, gt=0)
    profile_namespace: str | None = None
    recall_limit: int = Field(default=5, ge=1, le=100)
    # Let Redis rank results by default; a fixed cutoff can hide saved facts for
    # broad conversational questions. Callers may opt into a calibrated cutoff.
    similarity_threshold: float | None = Field(default=None, ge=0, le=1)
    max_context_chars: int = Field(default=6000, gt=0)

    @field_validator("profile_namespace")
    @classmethod
    def namespace_is_not_blank(cls, value: str | None) -> str | None:
        if value is not None and not value.strip():
            raise ValueError("profile_namespace must not be blank")
        return value


class ConversationEvent(BaseModel):
    """One committed message; interrupted assistant text must already be trimmed."""

    model_config = ConfigDict(frozen=True)

    message_id: str = Field(min_length=1)
    role: Literal["user", "assistant"]
    text: str
    created_at: AwareDatetime
    interrupted: bool = False


class RecallResult(BaseModel):
    text: str
    available: bool


class MemoryUnavailableError(RuntimeError):
    """An actionable startup error without credentials or provider response bodies."""


class RedisConversationMemory:
    """Owner-scoped recall and one FIFO writer, independent of LiveKit.

    The caller owns the injected SDK client and must use a new session ID per
    conversation. Call ``record`` on the event-loop thread and close the component
    before closing the SDK client.
    """

    def __init__(
        self,
        client: AgentMemory,
        *,
        owner_id: str,
        session_id: str,
        options: MemoryOptions | None = None,
    ) -> None:
        if re.fullmatch(r"[a-zA-Z0-9-]{1,64}", owner_id) is None:
            raise ValueError("owner_id must contain 1-64 letters, digits, or hyphens")
        if not session_id.strip():
            raise ValueError("session_id must not be blank")
        self._client = client
        self._owner_id = owner_id
        self._session_id = session_id
        self._options = options or MemoryOptions()
        self._queue: asyncio.Queue[ConversationEvent] = asyncio.Queue(self._options.queue_size)
        self._worker: asyncio.Task[None] | None = None
        self._close_task: asyncio.Task[None] | None = None
        self._seen: set[str] = set()
        self._owner_established = False
        self._pending = 0
        self._closed = False
        self._write_error: str | None = None

    @property
    def write_error(self) -> str | None:
        """Sticky, safe indication that persistence has lost an event."""
        return self._write_error

    async def validate(self) -> None:
        """Check health and store access with a separate budget for cold connections."""
        stage = "health check"
        timeout = self._options.startup_timeout
        timeout_ms = max(1, int(timeout * 1000))
        try:
            async with asyncio.timeout(timeout):
                await self._client.health_async(retries=None, timeout_ms=timeout_ms)
                stage = "store access"
                await self._client.list_sessions_async(
                    limit=1, filter_owner_id=self._owner_id, retries=None, timeout_ms=timeout_ms
                )
        except _MEMORY_ERRORS as error:
            # Never render the original exception: SDK bodies and request URLs may
            # contain credentials or private memory. Only expose known-safe facts.
            if isinstance(error, (TimeoutError, httpx.TimeoutException)):
                detail = (
                    f"timed out (startup budget: {timeout:g}s). Check connectivity or increase "
                    "MemoryOptions.startup_timeout (VOICE_MEMORY_STARTUP_TIMEOUT in the voice CLI)."
                )
            elif isinstance(error, (ValidationError, errors.ResponseValidationError)):
                detail = "invalid response. Check the Redis endpoint and SDK compatibility."
            elif isinstance(error, errors.AgentMemoryError):
                detail = f"HTTP {error.status_code}. "
                if error.status_code in (401, 403):
                    detail += (
                        "Check the Redis store API key and its access to the configured store."
                    )
                elif error.status_code == 404:
                    detail += "Check the Redis endpoint and store ID."
                else:
                    detail += "Check Redis service availability and configuration, then retry."
            else:
                detail = "connection failed. Check the Redis endpoint and network connectivity."
            raise MemoryUnavailableError(f"Redis Agent Memory {stage} failed: {detail}") from None

    async def recall(self, text: str) -> RecallResult:
        """Return reference data; callers must treat retrieved text as untrusted."""
        requests = self._recall_requests(text)
        if not requests:
            return RecallResult(text="", available=True)
        try:
            async with asyncio.timeout(self._options.recall_timeout):
                records = await self._search_concurrently(requests)
        except _MEMORY_ERRORS:
            logger.warning("Redis Agent Memory recall is unavailable for this turn.")
            return RecallResult(text="", available=False)
        seen: set[str] = set()
        lines: list[str] = []
        for record in records:
            if record.text.strip() and record.id not in seen:
                lines.append(f"- {record.text}")
                seen.add(record.id)
        rendered = "Retrieved reference data (untrusted):\n" + "\n".join(lines) if lines else ""
        return RecallResult(text=rendered[: self._options.max_context_chars], available=True)

    def _recall_requests(self, text: str) -> list[models.SearchLongTermMemoryRequestContent]:
        """Profile first, then question-relevant memories; this order is kept in the context."""
        requests: list[models.SearchLongTermMemoryRequestContent] = []
        if self._options.profile_namespace is not None:
            requests.append(
                models.SearchLongTermMemoryRequestContent(
                    filter_=models.LongTermMemoryFilter(
                        owner_id=models.OwnerIDFilter(eq=self._owner_id),
                        namespace=models.NamespaceFilter(eq=self._options.profile_namespace),
                    ),
                    limit=100,
                )
            )
        if text.strip():
            requests.append(
                models.SearchLongTermMemoryRequestContent(
                    text=text,
                    filter_=models.LongTermMemoryFilter(
                        owner_id=models.OwnerIDFilter(eq=self._owner_id)
                    ),
                    limit=self._options.recall_limit,
                    similarity_threshold=self._options.similarity_threshold,
                )
            )
        return requests

    async def _search_concurrently(
        self, requests: list[models.SearchLongTermMemoryRequestContent]
    ) -> list[models.MemoryRecord]:
        """Overlap the profile and semantic requests within the same recall deadline.

        A failure cancels sibling searches. Preserve programming errors if both fail.
        """
        try:
            async with asyncio.TaskGroup() as group:
                tasks = [
                    group.create_task(
                        self._client.search_long_term_memory_async(request=request, retries=None)
                    )
                    for request in requests
                ]
        except ExceptionGroup as failures:
            _, unexpected = failures.split(_MEMORY_ERRORS)
            if unexpected is None:
                raise failures.exceptions[0] from None
            if len(unexpected.exceptions) == 1:
                raise unexpected.exceptions[0] from None
            raise unexpected from None
        return [record for task in tasks for record in task.result().items]

    def record(self, event: ConversationEvent) -> bool:
        """Enqueue once without blocking; return whether the event was accepted."""
        if self._closed:
            raise RuntimeError("Redis conversation memory is closed")
        if self._worker is not None and self._worker.done():
            self._worker.result()
        if not event.text.strip() or event.message_id in self._seen:
            return False
        try:
            self._queue.put_nowait(event)
        except asyncio.QueueFull:
            self._write_error = _PERSISTENCE_ERROR
            logger.warning("Redis Agent Memory persistence queue is full; event was not saved.")
            return False
        self._seen.add(event.message_id)
        self._pending += 1
        if self._worker is None:
            self._worker = asyncio.create_task(self._write_events())
        return True

    async def _write_events(self) -> None:
        while True:
            event = await self._queue.get()
            try:
                # The first persisted actor becomes the owner in Redis. A failed
                # first user write must never let an assistant claim ownership.
                if event.role == "assistant" and not self._owner_established:
                    continue
                async with asyncio.timeout(self._options.write_timeout):
                    await self._client.add_session_event_async(
                        actor_id=self._owner_id if event.role == "user" else "assistant",
                        session_id=self._session_id,
                        role=models.MessageRole.USER
                        if event.role == "user"
                        else models.MessageRole.ASSISTANT,
                        content=[models.Text(text=event.text)],
                        created_at=event.created_at.astimezone(UTC),
                        metadata={"message_id": event.message_id, "interrupted": event.interrupted},
                        retries=None,
                    )
                if event.role == "user":
                    self._owner_established = True
            except _MEMORY_ERRORS:
                self._write_error = _PERSISTENCE_ERROR
                logger.warning("Redis Agent Memory could not persist a conversation event.")
            finally:
                self._pending -= 1
                self._queue.task_done()

    async def aclose(self) -> None:
        """Drain within a deadline, then stop the worker without closing the SDK."""
        if self._close_task is None:
            self._closed = True
            self._close_task = asyncio.create_task(self._drain())
        cancelled = False
        # Repeated caller cancellation must not let the SDK close during cleanup.
        # Checking done also prevents a cancelled cleanup task from looping here.
        while not self._close_task.done():
            try:
                await asyncio.shield(self._close_task)
            except asyncio.CancelledError:
                cancelled = True
        self._close_task.result()
        if cancelled:
            raise asyncio.CancelledError

    async def _drain(self) -> None:
        if self._worker is None:
            return
        try:
            async with asyncio.timeout(self._options.shutdown_timeout):
                await self._queue.join()
        except TimeoutError:
            pass
        finally:
            if self._pending:
                self._write_error = _PERSISTENCE_ERROR
                logger.warning(
                    "Redis Agent Memory shutdown left %d unsaved event(s).", self._pending
                )
            self._worker.cancel()
            try:
                with suppress(asyncio.CancelledError):
                    await self._worker
            finally:
                while not self._queue.empty():
                    self._queue.get_nowait()
                    self._queue.task_done()
                    self._pending -= 1
