"""A publisher that keeps what it's given (Step 5.3), for tests of the worker's events."""

import uuid
from dataclasses import dataclass, field

from support_agent.events import Event


@dataclass
class RecordingEvents:
    published: list[tuple[uuid.UUID, uuid.UUID, Event]] = field(default_factory=list)

    async def publish(self, tenant_id: uuid.UUID, conversation_id: uuid.UUID, event: Event) -> None:
        self.published.append((tenant_id, conversation_id, event))

    def summary(self) -> list[str]:
        """Each event in a word or two: `run started`, `step billing/manager`, `reply`."""
        out = []
        for _, _, e in self.published:
            if e.type == "run":
                out.append(f"run {e.status}" + (" (resumed)" if e.resumed else ""))
            elif e.type == "step":
                out.append(f"step {e.agent}/{e.node}")
            else:
                out.append("reply")
        return out
