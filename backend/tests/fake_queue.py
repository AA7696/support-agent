"""An in-memory JobQueue (Step 5.1), for tests that don't need the real ElasticMQ."""

import itertools

from support_agent.queue import Job, Received


class FakeQueue:
    """Records what was sent and deleted. `deliver()` hands out a sent job, counting
    receives the way SQS does. `fail_sends` makes send() raise, like a queue that's down."""

    def __init__(self, fail_sends: Exception | None = None):
        self.sent: list[Job] = []
        self.deleted: list[str] = []
        self.fail_sends = fail_sends
        self.receives: dict[str, int] = {}
        self.pending: list[Received] = []  # what receive() returns next, in order
        self._ids = itertools.count(1)

    async def send(self, job: Job) -> str:
        if self.fail_sends is not None:
            raise self.fail_sends
        self.sent.append(job)
        return f"msg-{len(self.sent)}"

    def deliver(self, job: Job | str, message_id: str = "msg-1") -> Received:
        """One receive of a message: its count goes up each time the same id is delivered."""
        self.receives[message_id] = self.receives.get(message_id, 0) + 1
        body = job if isinstance(job, str) else job.to_body()
        return Received(message_id, body, f"receipt-{next(self._ids)}", self.receives[message_id])

    async def receive(self, *, wait_seconds: int) -> list[Received]:
        return [self.pending.pop(0)] if self.pending else []

    async def delete(self, receipt_handle: str) -> None:
        self.deleted.append(receipt_handle)
