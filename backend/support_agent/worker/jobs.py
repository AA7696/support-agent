"""Handling one job from the queue (Step 5.1), safely even when SQS delivers it twice.

    receive ─▶ claim the run ─▶ run the agents ─▶ save the reply ─▶ delete the job
                   │ already finished: delete the job, do nothing else
                   │ another worker is on it right now: leave the job, it comes back later
                   └ the agents raise: no delete, so SQS delivers it again; on the queue's
                     last receive the run is marked failed and the job moves to the DLQ

Why each step is safe to repeat:
- **Claim** is a compare-and-set: `UPDATE ... SET status='running' WHERE status='queued'`.
  Two workers can't both win it. A run still "running" after half the visibility timeout
  is taken as abandoned (its worker died, so SQS delivered the job again) and can be
  claimed once more.
- **Save** writes the reply, the run's result and the conversation's status in one
  transaction, and `messages.agent_run_id` is unique: if two workers ever finish the
  same run, the second commit fails and nothing is doubled.
- **Delete** comes last. A crash before it only means the job comes back, finds the run
  finished, and is deleted then.
- **Resume** (Step 5.2): the agents save each step under the run's thread, so a claimed
  run that was cut off (abandoned, or queued again after a failure) continues from its
  last checkpoint instead of starting over. Only the interrupted step runs again.

- **Policy** (Step 6.1): the claim also loads the tenant's policy rules, and every tool
  call's decision is written to `tool_calls` as it happens, each in its own short
  session. A tenant without valid rules gets none: every tool is denied (fail closed).

- **Approval** (Step 6.2): a run can end *paused*, waiting for a person to decide on an
  action (approvals.py). The worker then marks the run waiting_approval and the
  conversation needs_approval, posts a holding reply and deletes the job: nothing waits
  in the queue or in memory, the run's state is in its checkpoints. The api queues the run
  again once every paused action is decided; the claim then loads those decisions and the
  agents resume from the pause.

- **Identity and flags** (Step 6.3): the claim also loads the conversation's customer,
  verified by the api from the customer token, so the policy can refuse every order that
  isn't theirs. When triage flags the message as suspicious, the flag is saved on the
  message (its own short session) and published, and the rest of the run treats every
  action as needing a person. A resumed run gets the saved flag back at the claim.

- **Live updates** (Step 5.3): the run's status, each finished node and the reply are
  published to the conversation's Redis stream, each after the database has it. Best
  effort: a publish that fails is logged and skipped, never a reason to fail the run.

No database transaction stays open while the agents run (about a minute): the claim and
the save each use their own short session.
"""

import logging
import uuid
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, Literal, Protocol

from pydantic import ValidationError
from sqlalchemy import and_, delete, func, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from support_agent.agents.hand_loop import HOLDING_REPLY, AgentResult
from support_agent.approvals import (
    ApprovalDecision,
    ApprovalRequest,
    ApprovalStore,
    OpenedApproval,
)
from support_agent.checkpoints import thread_id_for
from support_agent.config import ModelPrice, settings
from support_agent.db.models import (
    AgentRun,
    AgentRunStatus,
    Approval,
    ApprovalStatus,
    Conversation,
    ConversationStatus,
    Customer,
    Message,
    MessageSender,
    Tenant,
    TenantPolicy,
    ToolCall,
    ToolCallStatus,
    TraceSpan,
)
from support_agent.db.session import tenant_session
from support_agent.events import (
    EventPublisher,
    FlagCallback,
    FlagEvent,
    NoEvents,
    ReplyEvent,
    RunEvent,
    StepCallback,
    StepEvent,
)
from support_agent.policy import NO_RULES, PolicyRules, Recorder, RunFlag, ToolCallRecord
from support_agent.queue import JobQueue, Received
from support_agent.trace import build_trace

logger = logging.getLogger(__name__)

# What happened to a job, for the log and the tests.
Outcome = Literal[
    "answered",  # the reply is saved and the job deleted
    "waiting_approval",  # paused for a person: holding reply saved, job deleted
    "withheld",  # finished, but a staff member had taken over: reply kept, not posted
    "already_done",  # the run had finished (or doesn't exist): job deleted, nothing run
    "busy",  # another worker is running it right now: job left for later
    "will_retry",  # the agents failed: job left, SQS delivers it again
    "failed",  # failed on the queue's last receive: run marked failed, job goes to the DLQ
    "malformed",  # not a job at all: left to reach the DLQ, where a person can look
]

MAX_ERROR_LENGTH = 2000


@dataclass(frozen=True)
class RunPolicy:
    """What the agents need for the policy engine (Step 6.1): the tenant's rules, where to
    record each decision, and the run's id for refund idempotency keys. Since Step 6.2
    also where to open approvals and, on a resume, what people decided (approval id ->
    decision as JSON)."""

    rules: PolicyRules
    record: Recorder
    run_key: str
    approvals: ApprovalStore | None = None
    decisions: dict[str, dict[str, Any]] = field(default_factory=dict)
    # Step 6.3: the run's verified customer (None: ownership isn't checked), the flag that
    # every decision reads, and what to call when triage flags the message.
    customer: str | None = None
    flag: RunFlag = field(default_factory=RunFlag)
    on_flag: FlagCallback | None = None


class AgentRunner(Protocol):
    """Answers one customer message for a tenant, saving its progress under `thread_id`
    (Step 5.2), awaiting `on_step(agent, node)` as each node finishes (Step 5.3) and
    checking every tool call against `policy` (Step 6.1). The real one runs the triage
    graph against the tenant's store (worker/runner.py); tests pass a fake."""

    async def __call__(
        self,
        question: str,
        tenant: Tenant,
        thread_id: str,
        on_step: StepCallback,
        policy: RunPolicy,
    ) -> AgentResult: ...


@dataclass(frozen=True)
class Claimed:
    question: str
    tenant: Tenant
    conversation_id: uuid.UUID
    rules: PolicyRules = NO_RULES
    policy_version: int | None = None
    # The people's decisions on this run's paused actions, for a resume (Step 6.2).
    decisions: dict[str, dict[str, Any]] = field(default_factory=dict)
    # The conversation's customer and the message (Step 6.3): who may act on which orders,
    # and the flag already saved on the message, if any (a resumed run).
    customer_email: str | None = None
    message_id: uuid.UUID | None = None
    flag_reason: str | None = None


@dataclass
class JobHandler:
    queue: JobQueue
    sessions: async_sessionmaker[AsyncSession]
    run_agents: AgentRunner
    max_receives: int
    # A "running" run older than this is taken as abandoned: half the visibility timeout,
    # so a redelivered job (which appears only after the whole timeout) always finds it so.
    stale_after: timedelta
    events: EventPublisher = field(default_factory=NoEvents)
    # Prices for the trace's cost (Step 7.2, D-042).
    prices: Mapping[str, ModelPrice] = field(default_factory=lambda: settings.model_prices)

    async def handle(self, received: Received) -> Outcome:
        job = received.job
        if job is None:
            logger.error("Message %s is not a job: %.200r", received.message_id, received.body)
            return "malformed"
        claim = await self.claim(job.tenant_id, job.agent_run_id)
        if claim in ("already_done", "busy"):
            if claim == "already_done":
                await self.queue.delete(received.receipt_handle)
            logger.info("Run %s: %s", job.agent_run_id, claim)
            return claim
        assert isinstance(claim, Claimed)
        tenant_id, run_id, conversation_id = job.tenant_id, job.agent_run_id, claim.conversation_id

        async def publish(event: RunEvent | StepEvent | ReplyEvent | FlagEvent) -> None:
            await self.events.publish(tenant_id, conversation_id, event)

        async def on_step(agent: str, node: str) -> None:
            await publish(StepEvent(run_id=run_id, agent=agent, node=node))

        async def record(call: ToolCallRecord) -> None:
            await self.record_tool_call(tenant_id, run_id, claim.policy_version, call)

        flag = RunFlag(claim.flag_reason)
        message_id = claim.message_id

        async def on_flag(reason: str) -> None:
            first = flag.reason is None
            flag.reason = reason  # from now on, every action of this run needs a person
            if first and message_id is not None:
                await self.flag_message(tenant_id, message_id, reason)
                await publish(FlagEvent(run_id=run_id, message_id=message_id, reason=reason))

        approvals = DbApprovals(self.sessions, tenant_id, run_id, conversation_id)
        policy = RunPolicy(
            claim.rules,
            record,
            str(run_id),
            approvals,
            claim.decisions,
            customer=claim.customer_email,
            flag=flag,
            on_flag=on_flag,
        )
        await publish(RunEvent(run_id=run_id, status="started", resumed=bool(claim.decisions)))
        try:
            thread_id = thread_id_for(job.tenant_id, job.agent_run_id)
            result = await self.run_agents(claim.question, claim.tenant, thread_id, on_step, policy)
        except Exception as exc:
            last = received.receive_count >= self.max_receives
            await self.record_failure(job.tenant_id, job.agent_run_id, exc, last=last)
            await publish(RunEvent(run_id=run_id, status="failed" if last else "will_retry"))
            logger.exception(
                "Run %s failed (receive %d of %d)",
                job.agent_run_id,
                received.receive_count,
                self.max_receives,
            )
            return "failed" if last else "will_retry"
        if result.stop_reason == "waiting_approval":
            paused, message_id = await self.pause(job.tenant_id, job.agent_run_id, result)
            if message_id is not None:
                await publish(
                    ReplyEvent(run_id=run_id, message_id=message_id, content=HOLDING_REPLY)
                )
            if paused:
                await publish(RunEvent(run_id=run_id, status="waiting_approval"))
            await self.queue.delete(received.receipt_handle)
            logger.info("Run %s: waiting for %s", job.agent_run_id, result.waiting_for)
            return "waiting_approval"
        saved, message_id = await self.save(job.tenant_id, job.agent_run_id, result)
        if saved == "withheld":
            await publish(RunEvent(run_id=run_id, status="withheld", resumed=result.resumed))
        if message_id is not None:  # saved by this worker, so announced by it
            await publish(ReplyEvent(run_id=run_id, message_id=message_id, content=result.answer))
            status = "answered" if result.stop_reason == "answered" else "handed_over"
            await publish(RunEvent(run_id=run_id, status=status, resumed=result.resumed))
        await self.queue.delete(received.receipt_handle)
        logger.info("Run %s: %s (%s)", job.agent_run_id, saved, result.stop_reason)
        return saved

    async def claim(
        self, tenant_id: uuid.UUID, run_id: uuid.UUID
    ) -> Claimed | Literal["already_done", "busy"]:
        """Take the run for this worker, atomically. A session for the job's tenant: a job
        naming another tenant's run simply finds nothing."""
        async with tenant_session(tenant_id, factory=self.sessions) as session:
            stale = func.now() - self.stale_after
            claimed = await session.scalar(
                update(AgentRun)
                .where(
                    AgentRun.id == run_id,
                    or_(
                        AgentRun.status == AgentRunStatus.QUEUED,
                        and_(
                            AgentRun.status == AgentRunStatus.RUNNING, AgentRun.started_at < stale
                        ),
                    ),
                )
                .values(status=AgentRunStatus.RUNNING, started_at=func.now())
                .returning(AgentRun.id)
                .execution_options(synchronize_session=False)
            )
            if claimed is None:
                current = await session.scalar(select(AgentRun.status).where(AgentRun.id == run_id))
                return "busy" if current == AgentRunStatus.RUNNING else "already_done"
            run = await session.get_one(AgentRun, run_id)
            trigger = await session.get_one(Message, run.trigger_message_id)
            tenant = await session.get_one(Tenant, tenant_id)
            rules, version = await self.load_rules(session, tenant_id)
            decided = await session.scalars(
                select(Approval).where(
                    Approval.agent_run_id == run_id, Approval.status != ApprovalStatus.PENDING
                )
            )
            decisions = {str(a.id): decision_of(a).model_dump(mode="json") for a in decided}
            conversation = await session.get_one(Conversation, run.conversation_id)
            customer = await session.get_one(Customer, conversation.customer_id)
            await session.commit()
            return Claimed(
                trigger.content,
                tenant,
                run.conversation_id,
                rules,
                version,
                decisions,
                customer_email=customer.email,
                message_id=trigger.id,
                flag_reason=trigger.flag_reason,
            )

    async def load_rules(
        self, session: AsyncSession, tenant_id: uuid.UUID
    ) -> tuple[PolicyRules, int | None]:
        """The tenant's rules and their version. Missing or invalid rules mean no rules:
        the agents still answer, but every tool is denied (fail closed)."""
        row = await session.scalar(select(TenantPolicy))  # the tenant filter applies
        if row is None:
            logger.error("Tenant %s has no policy rules; denying every tool", tenant_id)
            return NO_RULES, None
        try:
            return PolicyRules.model_validate(row.rules), row.version
        except ValidationError:
            logger.exception("Tenant %s has invalid policy rules; denying every tool", tenant_id)
            return NO_RULES, row.version

    async def record_tool_call(
        self,
        tenant_id: uuid.UUID,
        run_id: uuid.UUID,
        version: int | None,
        call: ToolCallRecord,
    ) -> None:
        """One tool call and its policy decision, for the audit trail. Its own commit, so
        the record stays even if the run fails later."""
        async with tenant_session(tenant_id, factory=self.sessions) as session:
            session.add(
                ToolCall(
                    agent_run_id=run_id,
                    agent_name=call.agent,
                    tool_name=call.tool,
                    arguments=call.arguments,
                    result=call.result,
                    status=ToolCallStatus(call.status),
                    policy_decision=call.decision,
                    policy_rule=call.rule,
                    policy_version=version,
                    started_at=call.started_at,
                    finished_at=call.finished_at,
                    approval_id=call.approval_id,
                )
            )
            await session.commit()

    async def flag_message(self, tenant_id: uuid.UUID, message_id: uuid.UUID, reason: str) -> None:
        """Mark the customer's message as suspicious, for staff (Step 6.3). Kept if it was
        already flagged (a node that ran again). A failed write is logged; the run's own
        flag still holds."""
        try:
            async with tenant_session(tenant_id, factory=self.sessions) as session:
                message = await session.get_one(Message, message_id)
                if message.flag_reason is None:
                    message.flag_reason = reason[:MAX_ERROR_LENGTH]
                    message.flagged_at = func.now()
                    await session.commit()
        except Exception:
            logger.exception("Couldn't flag message %s", message_id)

    async def pause(
        self, tenant_id: uuid.UUID, run_id: uuid.UUID, result: AgentResult | None = None
    ) -> tuple[bool, uuid.UUID | None]:
        """The run waits for people: its status, the conversation's, and a holding reply
        for the customer, all or nothing. Returns whether this worker paused it (False if
        the run had already left "running": another worker got there first) and the
        holding reply's id. No reply, and the status stays, if a staff member has taken
        over (Step 7.3): they are talking to the customer, and see the approval anyway."""
        async with tenant_session(tenant_id, factory=self.sessions) as session:
            run = await session.get_one(AgentRun, run_id)
            if run.status != AgentRunStatus.RUNNING:
                return False, None
            conversation = await self.locked_conversation(session, run.conversation_id)
            run.status = AgentRunStatus.WAITING_APPROVAL
            holding = None
            if not taken_over(conversation):
                conversation.status = ConversationStatus.NEEDS_APPROVAL
                conversation.last_message_at = func.now()
                # Not tied to the run: its one reply (messages.agent_run_id is unique) is
                # the real answer, posted after the decision.
                holding = Message(
                    conversation_id=conversation.id,
                    sender=MessageSender.AI,
                    content=HOLDING_REPLY,
                )
                session.add(holding)
            if result is not None:
                await self.write_trace(session, run, result)
            await session.commit()
            return True, holding.id if holding else None

    async def withhold(
        self, session: AsyncSession, run: AgentRun, result: AgentResult
    ) -> tuple[Outcome, None]:
        """A staff member took over while the run worked (Step 7.3): the run is done, and
        its answer stays on the run for them to read, but the customer doesn't get it."""
        if run.status == AgentRunStatus.SUCCEEDED:  # another worker finished it first
            return "already_done", None
        run.status = AgentRunStatus.SUCCEEDED
        run.finished_at = func.now()
        run.error = None
        run.unsent_reply = result.answer
        run.input_tokens, run.output_tokens = result.input_tokens, result.output_tokens
        if result.resumed:
            run.resumes += 1
        await self.write_trace(session, run, result)
        await session.commit()
        return "withheld", None

    async def locked_conversation(
        self, session: AsyncSession, conversation_id: uuid.UUID
    ) -> Conversation:
        """The conversation, locked until the commit (Step 7.3). A staff member taking over
        locks it too, so either the takeover comes first and the run sees it, or the
        reply is saved first and the takeover comes after it: never both at once."""
        conversation = await session.scalar(
            select(Conversation).where(Conversation.id == conversation_id).with_for_update()
        )
        assert conversation is not None  # the run's foreign key
        return conversation

    async def save(
        self, tenant_id: uuid.UUID, run_id: uuid.UUID, result: AgentResult
    ) -> tuple[Outcome, uuid.UUID | None]:
        """The reply, the run's result and the conversation's status, all or nothing.
        Returns the outcome and the reply's id (None if another worker saved first, or if
        a staff member took over meanwhile: then the answer is kept, not posted)."""
        async with tenant_session(tenant_id, factory=self.sessions) as session:
            run = await session.get_one(AgentRun, run_id)
            conversation = await self.locked_conversation(session, run.conversation_id)
            if taken_over(conversation):
                return await self.withhold(session, run, result)
            reply = Message(
                conversation_id=conversation.id,
                sender=MessageSender.AI,
                content=result.answer,
                agent_run_id=run.id,
            )
            session.add(reply)
            run.status = AgentRunStatus.SUCCEEDED
            run.finished_at = func.now()
            run.error = None
            run.input_tokens, run.output_tokens = result.input_tokens, result.output_tokens
            if result.resumed:
                run.resumes += 1
            conversation.last_message_at = func.now()
            if result.stop_reason != "answered":  # the agents handed over: a person takes it
                conversation.status = ConversationStatus.HUMAN_HANDLING
            try:
                # In the try: replacing the spans flushes the reply first, which is where
                # a second worker's duplicate reply fails.
                await self.write_trace(session, run, result)
                await session.commit()
            except IntegrityError:
                # The unique reply per run: another worker finished this run first.
                await session.rollback()
                logger.warning("Run %s already has a reply; this one is dropped", run_id)
                return "already_done", None
        return "answered", reply.id

    async def write_trace(self, session: AsyncSession, run: AgentRun, result: AgentResult) -> None:
        """Replace the run's spans with the trace of this result, and price the run (Step
        7.2). In the caller's transaction: the trace is saved with the reply, or not at all.
        A resumed run's result holds everything from before the pause too, so the trace is
        always rebuilt whole."""
        root = build_trace(result, self.prices)
        await session.execute(delete(TraceSpan).where(TraceSpan.agent_run_id == run.id))
        ids: dict[int, uuid.UUID] = {}
        for span, parent, position in root.walk():  # parents first: their ids exist
            row_id = uuid.uuid4()
            ids[id(span)] = row_id
            session.add(
                TraceSpan(
                    id=row_id,
                    agent_run_id=run.id,
                    parent_id=ids[id(parent)] if parent is not None else None,
                    position=position,
                    kind=span.kind,
                    name=span.name[:120],
                    agent=span.agent[:80],
                    started_at=datetime.fromtimestamp(span.started_at, UTC)
                    if span.started_at
                    else None,
                    seconds=span.seconds,
                    model=span.model,
                    input_tokens=span.input_tokens,
                    cached_tokens=span.cached_tokens,
                    output_tokens=span.output_tokens,
                    cost_micro_usd=span.cost_micro_usd,
                    details=span.details,
                )
            )
        run.cost_micro_usd = root.cost_micro_usd

    async def record_failure(
        self, tenant_id: uuid.UUID, run_id: uuid.UUID, exc: Exception, *, last: bool
    ) -> None:
        """Queued again for the next delivery, or, on the last one, failed for good: the
        conversation then needs a person, since no reply is coming."""
        async with tenant_session(tenant_id, factory=self.sessions) as session:
            run = await session.get_one(AgentRun, run_id)
            run.error = f"{type(exc).__name__}: {exc}"[:MAX_ERROR_LENGTH]
            if last:
                run.status = AgentRunStatus.FAILED
                run.finished_at = func.now()
                conversation = await session.get_one(Conversation, run.conversation_id)
                conversation.status = ConversationStatus.HUMAN_HANDLING
            else:
                run.status = AgentRunStatus.QUEUED
            await session.commit()


def taken_over(conversation: Conversation) -> bool:
    """A staff member is answering this conversation themselves (Step 7.3)."""
    return (
        conversation.status == ConversationStatus.HUMAN_HANDLING
        and conversation.assigned_user_id is not None
    )


def decision_of(approval: Approval) -> ApprovalDecision:
    """A decided approval as the decision the paused tool call resumes with."""
    action = {
        ApprovalStatus.APPROVED: "approve",
        ApprovalStatus.EDITED: "edit",
        ApprovalStatus.REJECTED: "reject",
    }[approval.status]
    return ApprovalDecision(
        action=action,
        arguments=approval.edited_arguments,
        note=approval.note or "",
        approval_id=approval.id,
    )


@dataclass(frozen=True)
class DbApprovals:
    """The `approvals` table as the approver's store, for one run. Each open uses its own
    short session, like the tool-call records."""

    sessions: async_sessionmaker[AsyncSession]
    tenant_id: uuid.UUID
    run_id: uuid.UUID
    conversation_id: uuid.UUID

    async def open(self, request: ApprovalRequest) -> OpenedApproval:
        async with tenant_session(self.tenant_id, factory=self.sessions) as session:
            row = await self._find(session, request)
            if row is None:
                session.add(
                    Approval(
                        agent_run_id=self.run_id,
                        conversation_id=self.conversation_id,
                        agent_name=request.agent,
                        tool_name=request.tool,
                        subject=request.subject,
                        call_id=request.call_id,
                        arguments=request.arguments,
                        policy_rule=request.rule,
                        policy_reason=request.reason,
                    )
                )
                try:
                    await session.commit()
                except IntegrityError:  # opened at the same moment elsewhere: use that one
                    await session.rollback()
                row = await self._find(session, request)
                assert row is not None
            decided = row.status != ApprovalStatus.PENDING
            return OpenedApproval(
                row.id, row.status, row.call_id, decision_of(row) if decided else None
            )

    async def _find(self, session: AsyncSession, request: ApprovalRequest) -> Approval | None:
        return await session.scalar(
            select(Approval).where(
                Approval.agent_run_id == self.run_id,
                Approval.tool_name == request.tool,
                Approval.subject == request.subject,
            )
        )
