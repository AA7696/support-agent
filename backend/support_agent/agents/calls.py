"""When a model call happened, how long it took and with which model (Step 7.2).

Every turn (triage, manager, worker step, merge, supervisor) carries one `CallInfo`, so
the trace view can place it on a time line and price it (support_agent/trace.py). Times
are plain floats (Unix seconds) so the checkpoints need no new types beyond this one.
"""

import time
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class CallInfo:
    model: str = ""
    started_at: float = 0.0  # time.time() when the request was sent; 0: not measured
    seconds: float = 0.0
    cached_tokens: int = 0  # part of the input tokens served from OpenAI's prompt cache


class CallTimer:
    """Start it just before the request, ask it for the CallInfo after the reply."""

    def __init__(self) -> None:
        self.started_at = time.time()
        self._start = time.perf_counter()

    def seconds(self) -> float:
        return time.perf_counter() - self._start

    def info(self, model: str, usage: Any) -> CallInfo:
        details = getattr(usage, "input_tokens_details", None)
        return CallInfo(
            model=model,
            started_at=self.started_at,
            seconds=self.seconds(),
            cached_tokens=getattr(details, "cached_tokens", 0) or 0,
        )


# The default for turns made without a real call (fakes in tests, failures, old checkpoints).
NOT_MEASURED = CallInfo()
