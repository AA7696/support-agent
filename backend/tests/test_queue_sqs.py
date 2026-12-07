"""The real queue (Step 5.1): ElasticMQ from docker compose, the same API as Amazon SQS.

Each test makes its own pair of queues (a queue and its dead-letter queue, 3 receives
before it) with a 1-second visibility timeout, so a failed job comes back in a second
instead of five minutes, and deletes them afterwards. Skipped if ElasticMQ isn't running.
"""

import json
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

import pytest
from botocore.exceptions import BotoCoreError, ClientError
from httpx2 import AsyncClient

from support_agent.api import deps
from support_agent.db.models import AgentRun, AgentRunStatus
from support_agent.queue import Job, SqsQueue, sqs_client
from support_agent.worker.jobs import JobHandler
from tests.conftest import Staff, TwoTenants, customer_headers, login
from tests.test_worker_jobs import FakeAgents, answered, queued_run

pytestmark = pytest.mark.anyio


@dataclass
class Queues:
    main: SqsQueue
    dlq: SqsQueue


@pytest.fixture
async def queues() -> AsyncIterator[Queues]:
    client = sqs_client()
    name = f"test-{uuid.uuid4().hex[:12]}"
    try:
        dlq_url = client.create_queue(QueueName=f"{name}-dlq")["QueueUrl"]
    except (BotoCoreError, ClientError) as exc:
        pytest.skip(f"ElasticMQ not reachable (docker compose up -d): {exc}")
    dlq_arn = client.get_queue_attributes(QueueUrl=dlq_url, AttributeNames=["QueueArn"])[
        "Attributes"
    ]["QueueArn"]
    redrive = json.dumps({"deadLetterTargetArn": dlq_arn, "maxReceiveCount": "3"})
    url = client.create_queue(
        QueueName=name, Attributes={"VisibilityTimeout": "1", "RedrivePolicy": redrive}
    )["QueueUrl"]
    try:
        yield Queues(SqsQueue(client, url), SqsQueue(client, dlq_url))
    finally:
        client.delete_queue(QueueUrl=url)
        client.delete_queue(QueueUrl=dlq_url)


def handler(queue: SqsQueue, tenants: TwoTenants, agents: FakeAgents) -> JobHandler:
    return JobHandler(
        queue=queue,
        sessions=tenants.sessions,
        run_agents=agents,
        max_receives=3,
        stale_after=timedelta(seconds=150),
    )


async def test_a_job_goes_through_the_real_queue(queues: Queues) -> None:
    job = Job(uuid.uuid4(), uuid.uuid4())
    await queues.main.send(job)
    [received] = await queues.main.receive(wait_seconds=2)
    assert (received.job, received.receive_count) == (job, 1)
    await queues.main.delete(received.receipt_handle)
    assert await queues.main.receive(wait_seconds=0) == []
    assert await queues.main.is_reachable()


async def test_a_job_that_keeps_failing_ends_in_the_dead_letter_queue(
    queues: Queues, two_tenants: TwoTenants
) -> None:
    run = await queued_run(two_tenants, two_tenants.a)
    job = Job(run.id, two_tenants.a.tenant.id)
    await queues.main.send(job)
    agents = FakeAgents(*(RuntimeError("store down") for _ in range(3)))
    jobs = handler(queues.main, two_tenants, agents)

    outcomes = []
    for _ in range(3):  # each failed job reappears after the 1-second visibility timeout
        [received] = await queues.main.receive(wait_seconds=3)
        outcomes.append(await jobs.handle(received))
    assert outcomes == ["will_retry", "will_retry", "failed"]

    # The next receive finds it over the limit: SQS moves it to the dead-letter queue.
    assert await queues.main.receive(wait_seconds=2) == []
    [dead] = await queues.dlq.receive(wait_seconds=2)
    assert dead.job == job  # the same job, kept for a person to look at
    async with two_tenants.session_for(two_tenants.a) as s:
        assert (await s.get_one(AgentRun, run.id)).status == AgentRunStatus.FAILED


async def test_the_same_job_sent_twice_is_answered_once(
    queues: Queues, two_tenants: TwoTenants
) -> None:
    run = await queued_run(two_tenants, two_tenants.a)
    job = Job(run.id, two_tenants.a.tenant.id)
    await queues.main.send(job)
    await queues.main.send(job)
    agents = FakeAgents(answered())
    jobs = handler(queues.main, two_tenants, agents)

    outcomes = []
    for _ in range(2):
        [received] = await queues.main.receive(wait_seconds=2)
        outcomes.append(await jobs.handle(received))

    assert outcomes == ["answered", "already_done"]
    assert len(agents.calls) == 1
    assert await queues.main.receive(wait_seconds=2) == []  # both deleted
    assert await queues.dlq.receive(wait_seconds=0) == []


async def test_from_post_to_reply_through_the_real_queue(
    queues: Queues, api: AsyncClient, staff: Staff, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The checkpoint, end to end: the api queues, the worker answers, staff see it."""
    monkeypatch.setattr(deps, "default_queue", lambda: queues.main)
    a = staff.tenants.a
    body: dict[str, Any] = {
        "conversation_id": str(a.conversation.id),
        "content": "Where is ORD-10002?",
    }
    headers = customer_headers(a.customer.email)
    accepted = await api.post("/public/shop-a/messages", json=body, headers=headers)
    assert accepted.status_code == 202

    [received] = await queues.main.receive(wait_seconds=2)
    agents = FakeAgents(answered("Out for delivery, arriving tomorrow."))
    assert await handler(queues.main, staff.tenants, agents).handle(received) == "answered"
    assert agents.calls == [("Where is ORD-10002?", "shop-a")]

    r = await api.get(
        f"/conversations/{a.conversation.id}", headers=await login(api, staff.agent_a)
    )
    detail = r.json()
    assert [(m["sender"], m["content"]) for m in detail["messages"]][-2:] == [
        ("customer", "Where is ORD-10002?"),
        ("ai", "Out for delivery, arriving tomorrow."),
    ]
    [run] = detail["agent_runs"]
    assert (run["id"], run["status"]) == (accepted.json()["agent_run_id"], "succeeded")
