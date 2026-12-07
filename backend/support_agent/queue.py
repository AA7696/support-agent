"""The job queue between the api and the worker (D-008, Step 5.1).

    api ── send(Job) ──▶ agent-runs ── receive() ──▶ worker ── delete() once done
                             │ received 3 times, never deleted
                             ▼
                       agent-runs-dlq

A job holds only ids: the run to do and its tenant. Everything else is in Postgres, the
one source of truth, so no customer text sits in the queue.

SQS delivers each job *at least* once: a crash before delete(), or a run that outlasts the
visibility timeout, delivers it again. The worker therefore makes handling a job twice
harmless (worker/main.py); this module just moves messages.

boto3 is synchronous. Each call runs in a thread (asyncio.to_thread), so a 20-second long
poll doesn't block the event loop.
"""

import asyncio
import json
import uuid
from dataclasses import dataclass
from typing import TYPE_CHECKING, Protocol

import boto3
from botocore.exceptions import BotoCoreError, ClientError

from support_agent.config import settings

if TYPE_CHECKING:
    from types_boto3_sqs import SQSClient


@dataclass(frozen=True)
class Job:
    agent_run_id: uuid.UUID
    tenant_id: uuid.UUID

    def to_body(self) -> str:
        return json.dumps(
            {"agent_run_id": str(self.agent_run_id), "tenant_id": str(self.tenant_id)}
        )

    @classmethod
    def from_body(cls, body: str) -> "Job | None":
        """The job in a message body, or None if the body isn't one."""
        try:
            data = json.loads(body)
            return cls(uuid.UUID(data["agent_run_id"]), uuid.UUID(data["tenant_id"]))
        except (ValueError, KeyError, TypeError):
            return None


@dataclass(frozen=True)
class Received:
    """One received message. `receipt_handle` deletes it; `receive_count` is how many times
    it has been received, this time included. `job` is None for a malformed body."""

    message_id: str
    body: str
    receipt_handle: str
    receive_count: int

    @property
    def job(self) -> Job | None:
        return Job.from_body(self.body)


class JobQueue(Protocol):
    async def send(self, job: Job) -> str: ...

    async def receive(self, *, wait_seconds: int) -> list[Received]: ...

    async def delete(self, receipt_handle: str) -> None: ...


def sqs_client() -> "SQSClient":
    """An SQS client from the settings: ElasticMQ locally, the real SQS on AWS."""
    key = settings.aws_access_key_id
    secret = settings.aws_secret_access_key
    return boto3.client(
        "sqs",
        endpoint_url=settings.sqs_endpoint_url,
        region_name=settings.aws_region,
        aws_access_key_id=key.get_secret_value() if key else None,
        aws_secret_access_key=secret.get_secret_value() if secret else None,
    )


class SqsQueue:
    """One SQS queue, receiving one job at a time (the worker runs one job at a time)."""

    def __init__(self, client: "SQSClient", queue_url: str):
        self.client = client
        self.queue_url = queue_url

    async def send(self, job: Job) -> str:
        response = await asyncio.to_thread(
            self.client.send_message, QueueUrl=self.queue_url, MessageBody=job.to_body()
        )
        return response["MessageId"]

    async def receive(self, *, wait_seconds: int) -> list[Received]:
        response = await asyncio.to_thread(
            self.client.receive_message,
            QueueUrl=self.queue_url,
            MaxNumberOfMessages=1,
            WaitTimeSeconds=wait_seconds,
            MessageSystemAttributeNames=["ApproximateReceiveCount"],
        )
        return [
            Received(
                message_id=m["MessageId"],
                body=m["Body"],
                receipt_handle=m["ReceiptHandle"],
                receive_count=int(m.get("Attributes", {}).get("ApproximateReceiveCount", "1")),
            )
            for m in response.get("Messages", [])
        ]

    async def delete(self, receipt_handle: str) -> None:
        await asyncio.to_thread(
            self.client.delete_message, QueueUrl=self.queue_url, ReceiptHandle=receipt_handle
        )

    async def is_reachable(self) -> bool:
        """For the worker's startup check: does the queue exist and answer?"""
        try:
            await asyncio.to_thread(
                self.client.get_queue_attributes,
                QueueUrl=self.queue_url,
                AttributeNames=["QueueArn"],
            )
        except (BotoCoreError, ClientError):  # refused, unknown queue, no credentials...
            return False
        return True


_default: SqsQueue | None = None


def default_queue() -> SqsQueue:
    """The agent-runs queue from the settings, created on first use (one per process)."""
    global _default
    if _default is None:
        _default = SqsQueue(sqs_client(), settings.sqs_queue_url)
    return _default
