"""Live updates (Step 5.3): the worker publishes what happens in a run, the api streams it.

    worker ──XADD──▶ Redis stream per conversation ──XREAD──▶ api ──SSE──▶ browser

One Redis **stream** per conversation, not pub/sub: a stream keeps its entries, each with
an id like `1796457169123-0`, so a client that reconnects with `Last-Event-ID` gets exactly
the entries it missed. Plain pub/sub would have dropped them.

- **Key:** `tenant:{tenant_id}:conversation:{conversation_id}:events`, built only by
  `stream_key_for`, like the checkpoint thread ids: the tenant is part of the name.
- **Kept:** about `EVENTS_MAX_LENGTH` entries, for `EVENTS_TTL_SECONDS` after the last
  one. Older history is in the database and GET /conversations/{id}/steps.
- **Small events:** that something happened (a run started, a node finished, a reply was
  saved), never tool results or order data. The reply's text goes in its event, as staff
  can read it anyway.
- **Best effort:** publishing never fails a run. If Redis doesn't answer, the publisher
  logs once and skips publishing for `PAUSE_AFTER_FAILURE` seconds, so a dead Redis
  doesn't add a timeout to every step.
"""

import logging
import time
import uuid
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Annotated, Any, Literal, Protocol

from pydantic import BaseModel, Field, TypeAdapter
from redis.asyncio import Redis
from redis.exceptions import RedisError

from support_agent.config import settings

logger = logging.getLogger(__name__)

PAUSE_AFTER_FAILURE = 30.0  # seconds without publishing after Redis fails to answer
PUBLISH_TIMEOUT = 2.0  # seconds; publishing must never hold a run up for long
READ_BLOCK_MS = 5000  # how long one XREAD waits for news before the api checks in again
READ_TIMEOUT = READ_BLOCK_MS / 1000 + 5.0  # the reader's socket outlasts its longest XREAD


def now() -> datetime:
    return datetime.now(UTC)


RunStatus = Literal[
    "started",
    "answered",
    "handed_over",
    "waiting_approval",  # paused until a person decides (Step 6.2)
    "withheld",  # finished after a staff member took over: its reply wasn't sent (Step 7.3)
    "will_retry",
    "failed",
]


class RunEvent(BaseModel):
    """A run changed status. `resumed` is True when it carried on from a checkpoint."""

    type: Literal["run"] = "run"
    run_id: uuid.UUID
    status: RunStatus
    resumed: bool = False
    at: datetime = Field(default_factory=now)


class StepEvent(BaseModel):
    """A node of the agent graph finished: `agent` is `main`, `billing`,
    `billing/payments`... (the labels of /steps), `node` is the node's name."""

    type: Literal["step"] = "step"
    run_id: uuid.UUID
    agent: str
    node: str
    at: datetime = Field(default_factory=now)


class ReplyEvent(BaseModel):
    """The run's reply was saved as a message."""

    type: Literal["reply"] = "reply"
    run_id: uuid.UUID
    message_id: uuid.UUID
    content: str
    at: datetime = Field(default_factory=now)


class FlagEvent(BaseModel):
    """The customer's message was flagged as suspicious (Step 6.3), for staff to look at.
    `reason` is triage's sentence or the known phrase that matched."""

    type: Literal["flag"] = "flag"
    run_id: uuid.UUID
    message_id: uuid.UUID
    reason: str
    at: datetime = Field(default_factory=now)


class MessageEvent(BaseModel):
    """A message the api saved (Step 7.3): a customer's, a staff member's reply, or a
    system line such as "Asha from support joined the chat". `author` is the staff
    member's first name, the most a customer sees of them. `status` is the conversation's
    status after the change, so a chat can tell who answers next."""

    type: Literal["message"] = "message"
    message_id: uuid.UUID
    sender: Literal["customer", "staff", "system"]
    content: str
    author: str | None = None
    status: str
    at: datetime = Field(default_factory=now)


class InboxEvent(BaseModel):
    """Something changed in a conversation (Step 7.2), on the tenant's inbox stream: the
    staff inbox fetches the list again. `change` says what: a customer `message`, a `run`
    status (`status` set), a `reply`, a `flag` or a staff `decision` on an approval."""

    type: Literal["conversation"] = "conversation"
    conversation_id: uuid.UUID
    change: Literal["message", "run", "reply", "flag", "decision"]
    status: str | None = None
    at: datetime = Field(default_factory=now)


AnyEvent = RunEvent | StepEvent | ReplyEvent | FlagEvent | MessageEvent | InboxEvent
Event = Annotated[AnyEvent, Field(discriminator="type")]
event_adapter: TypeAdapter[AnyEvent] = TypeAdapter(Event)

# What the graph calls after each node finishes: (agent label, node name).
StepCallback = Callable[[str, str], Awaitable[None]]
# What the graph calls when triage flags the message as suspicious (Step 6.3): the reason.
FlagCallback = Callable[[str], Awaitable[None]]


def agent_label(namespace: str | tuple[str, ...]) -> str:
    """Which agent a node belongs to, from its namespace: a checkpoint's
    `billing:<task id>|payments:<task id>` or a stream's `("billing:<id>", "payments:<id>")`
    -> `billing/payments`; the top level (`` or `()`) -> `main`."""
    parts = namespace.split("|") if isinstance(namespace, str) else namespace
    names = [part.split(":")[0] for part in parts if part]
    return "/".join(names) or "main"


def stream_key_for(tenant_id: uuid.UUID, conversation_id: uuid.UUID) -> str:
    """The conversation's event stream, named with its tenant."""
    return f"tenant:{tenant_id}:conversation:{conversation_id}:events"


def inbox_key_for(tenant_id: uuid.UUID) -> str:
    """The tenant's inbox stream (Step 7.2): one small event per change to any of its
    conversations."""
    return f"tenant:{tenant_id}:inbox:events"


def inbox_event_for(conversation_id: uuid.UUID, event: Event) -> InboxEvent | None:
    """What a conversation event means for the inbox; steps change nothing it shows."""
    if isinstance(event, RunEvent):
        return InboxEvent(conversation_id=conversation_id, change="run", status=event.status)
    if isinstance(event, ReplyEvent | FlagEvent):
        return InboxEvent(conversation_id=conversation_id, change=event.type)
    if isinstance(event, MessageEvent):
        return InboxEvent(conversation_id=conversation_id, change="message", status=event.status)
    return None


class EventPublisher(Protocol):
    async def publish(
        self, tenant_id: uuid.UUID, conversation_id: uuid.UUID, event: Event
    ) -> None: ...


class NoEvents:
    """Publishes nothing: for the command line and tests that don't look at events."""

    async def publish(self, tenant_id: uuid.UUID, conversation_id: uuid.UUID, event: Event) -> None:
        return None


class RedisEvents:
    """Publishes to, and reads from, the conversations' Redis streams."""

    def __init__(self, redis: Redis, *, max_length: int, ttl_seconds: int):
        self.redis = redis
        self.max_length = max_length
        self.ttl_seconds = ttl_seconds
        self.paused_until = 0.0  # time.monotonic() before which publishing is skipped

    @classmethod
    def from_settings(
        cls, url: str | None = None, *, socket_timeout: float = PUBLISH_TIMEOUT
    ) -> "RedisEvents":
        """The worker publishes with the short default timeout; the api, which waits in
        XREAD, passes READ_TIMEOUT."""
        redis = Redis.from_url(
            url or settings.redis_url,
            decode_responses=True,
            socket_timeout=socket_timeout,
            socket_connect_timeout=PUBLISH_TIMEOUT,
        )
        return cls(
            redis, max_length=settings.events_max_length, ttl_seconds=settings.events_ttl_seconds
        )

    async def aclose(self) -> None:
        await self.redis.aclose()

    async def is_reachable(self) -> bool:
        try:
            return bool(await self.redis.ping())
        except (RedisError, OSError):
            return False

    async def publish(self, tenant_id: uuid.UUID, conversation_id: uuid.UUID, event: Event) -> None:
        """Append the event to the conversation's stream, trimmed and with its expiry
        renewed, and what it means for the inbox to the tenant's inbox stream (Step 7.2).
        Never raises: live updates are a convenience, the database is the truth."""
        writes = [(stream_key_for(tenant_id, conversation_id), event)]
        if (change := inbox_event_for(conversation_id, event)) is not None:
            writes.append((inbox_key_for(tenant_id), change))
        await self._append(writes)

    async def publish_inbox(self, tenant_id: uuid.UUID, event: InboxEvent) -> None:
        """Only the inbox stream: for changes made by the api (a customer's message, a
        staff decision), which have no conversation event of their own."""
        await self._append([(inbox_key_for(tenant_id), event)])

    async def _append(self, writes: list[tuple[str, Event]]) -> None:
        if time.monotonic() < self.paused_until:
            return
        try:
            async with self.redis.pipeline(transaction=False) as pipe:
                for key, event in writes:
                    pipe.xadd(
                        key,
                        {"type": event.type, "data": event.model_dump_json()},
                        maxlen=self.max_length,
                        approximate=True,
                    )
                    pipe.expire(key, self.ttl_seconds)
                await pipe.execute()
        except (RedisError, OSError) as exc:
            self.paused_until = time.monotonic() + PAUSE_AFTER_FAILURE
            logger.warning(
                "Couldn't publish a live update (%s); not publishing for %.0f s",
                exc,
                PAUSE_AFTER_FAILURE,
            )

    async def last_id(self, key: str) -> str:
        """The newest entry's id ("0" for an empty stream): where a reader that wants only
        new events starts. Unlike XREAD's "$", nothing slips by between two reads."""
        # With decode_responses: [(entry id, {field: value})], or [] for an empty stream.
        newest: list[tuple[str, Any]] = await self.redis.xrevrange(key, count=1)  # type: ignore[assignment]
        return newest[0][0] if newest else "0"

    async def read(
        self, key: str, after: str, *, block_ms: int = READ_BLOCK_MS, count: int = 100
    ) -> list[tuple[str, Event]]:
        """The entries after id `after` ("0": from the start), waiting up to `block_ms`
        for one to arrive. An empty list means nothing came in that time."""
        # With decode_responses: [[key, [(entry id, {field: value}), ...]]], or [] on timeout.
        reply: list[tuple[str, list[tuple[str, dict[str, str]]]]] = await self.redis.xread(
            {key: after}, count=count, block=block_ms
        )  # type: ignore[assignment]  # redis-py types it loosely
        entries: list[tuple[str, Event]] = []
        for _, items in reply or []:
            for entry_id, fields in items:
                entries.append((entry_id, event_adapter.validate_json(fields["data"])))
        return entries
