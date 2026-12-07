"""A supervisor that plays back a script (Step 4.4), for any test that runs the triage
graph. With no script it approves every draft, so tests about other steps can ignore it."""

from typing import Any, Literal

from support_agent.agents.supervisor import Problem, SupervisorTurn, Verdict
from support_agent.agents.triage import Department

IN, OUT = 40, 8  # tokens per review, for the tests that count them


def approve() -> Verdict:
    return Verdict(action="approve", problems=[], feedback="")


Check = Literal["accuracy", "policy", "tone"]


def retry(
    department: Department | None, quote: str, why: str, check: Check = "accuracy"
) -> Verdict:
    problem = Problem(check=check, department=department, quote=quote, why=why)
    return Verdict(action="retry", problems=[problem], feedback=f"Fix: {why}")


def escalate() -> Verdict:
    return Verdict(action="escalate", problems=[], feedback="")


class ScriptedSupervisor:
    """Returns the given verdicts in order (None: a refusal; an exception: raised), then
    approves everything. Records what each review was given."""

    def __init__(self, *verdicts: Verdict | Exception | None):
        self.verdicts = iter(verdicts)
        self.calls: list[dict[str, Any]] = []

    async def review(self, *, instructions: str, messages: list[dict[str, Any]]) -> SupervisorTurn:
        self.calls.append({"instructions": instructions, "messages": messages})
        verdict = next(self.verdicts, approve())
        if isinstance(verdict, Exception):
            raise verdict
        return SupervisorTurn(verdict, IN, OUT, error=None if verdict else "refused")

    @property
    def drafts(self) -> list[str]:
        """The draft each review checked: the last message of each call."""
        return [call["messages"][-1]["content"].split("\n\n", 1)[1] for call in self.calls]
