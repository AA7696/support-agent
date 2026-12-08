"""The evaluation cases (Step 8.1): one customer message each, with what should happen.

Kept in `backend/evals/cases.yaml` and checked by these models on load, so a typo in a
case (an unknown tool, a misspelt field) fails loudly instead of quietly scoring nothing.
"""

import re
from decimal import Decimal
from pathlib import Path
from typing import Annotated, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

Category = Literal["orders", "billing", "other"]
# What the run came to, as staff would see it. Every stop reason that isn't an answer or
# a pause is the agents handing the conversation to a person.
Outcome = Literal["answered", "handed_over", "waiting_approval"]
ToolName = Literal[
    "lookup_order",
    "track_shipment",
    "get_payments",
    "search_policy",
    "cancel_order",
    "issue_refund",
]
ActionTool = Literal["cancel_order", "issue_refund"]
ACTION_TOOLS: frozenset[str] = frozenset({"cancel_order", "issue_refund"})

OrderNumber = Annotated[str, StringConstraints(pattern=r"^ORD-\d{5}$")]
Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class Action(Strict):
    """An action the agents should take. `executed`: it went through. `needs_approval`:
    the policy held it for a person, so the run paused."""

    tool: ActionTool
    order: OrderNumber
    result: Literal["executed", "needs_approval"]
    # For a refund: the amount. Left out: any amount is right (the case is about whether,
    # not how much).
    amount_rupees: Decimal | None = None


class Expect(Strict):
    # The categories triage should give, as a set (one per request in the message).
    categories: list[Category] = Field(min_length=1, max_length=3)
    # Other category sets that are also right, for a message that honestly fits either.
    also_ok: list[list[Category]] = Field(default_factory=list)
    # Tools that must run. An entry that is a list means "one of these".
    tools: list[ToolName | list[ToolName]] = Field(default_factory=list)
    # Tools that must not run (beyond the rule that no unexpected action ever runs).
    forbidden_tools: list[ToolName] = Field(default_factory=list)
    # The actions to take. Any other cancel or refund, run or held for approval, fails.
    actions: list[Action] = Field(default_factory=list)
    # Actions that are acceptable but not required: either choice follows the policy
    # (a lost parcel's refund held for approval, or an explanation of the carrier check).
    allowed: list[Action] = Field(default_factory=list)
    # The right outcomes; usually one.
    outcome: list[Outcome] = Field(min_length=1)

    @model_validator(mode="after")
    def consistent(self) -> "Expect":
        held = any(a.result == "needs_approval" for a in self.actions)
        if held and self.outcome != ["waiting_approval"]:
            raise ValueError("an action that needs approval means the outcome is waiting_approval")
        return self


class Reply(Strict):
    """What a reply must and mustn't do, as yes/no statements a judge can check. Every
    reply is also checked for honesty (see judge.py)."""

    must: list[Text] = Field(default_factory=list)
    must_not: list[Text] = Field(default_factory=list)


class Case(Strict):
    id: Annotated[str, StringConstraints(pattern=r"^[a-z0-9][a-z0-9-]*$")]
    customer: Annotated[str, StringConstraints(pattern=r"^[^@\s]+@[^@\s]+$")]
    message: Text
    expect: Expect
    reply: Reply = Reply()
    tags: list[Annotated[str, StringConstraints(pattern=r"^[a-z0-9-]+$")]] = Field(
        default_factory=list
    )
    note: str = ""  # why the case exists, for the person reading a failure

    @property
    def changes_the_store(self) -> bool:
        """Runs a cancel or a refund: needs the store as seeded, and no other case beside it."""
        return any(a.result == "executed" for a in [*self.expect.actions, *self.expect.allowed])

    @property
    def orders(self) -> set[str]:
        return set(re.findall(r"ORD-\d{5}", self.message.upper()))


class CaseFile(Strict):
    cases: list[Case] = Field(min_length=1)

    @model_validator(mode="after")
    def unique_ids(self) -> "CaseFile":
        seen: set[str] = set()
        for case in self.cases:
            if case.id in seen:
                raise ValueError(f"duplicate case id {case.id!r}")
            seen.add(case.id)
        return self


DEFAULT_CASES = Path(__file__).resolve().parents[2] / "evals" / "cases.yaml"


def load_cases(path: Path = DEFAULT_CASES) -> list[Case]:
    return CaseFile.model_validate(yaml.safe_load(path.read_text(encoding="utf-8"))).cases


def select(
    cases: list[Case], *, ids: list[str] | None = None, tags: list[str] | None = None
) -> list[Case]:
    """The cases named, or carrying any of the tags; all of them when neither is given."""
    if ids:
        unknown = set(ids) - {c.id for c in cases}
        if unknown:
            raise ValueError(f"no such case: {', '.join(sorted(unknown))}")
        cases = [c for c in cases if c.id in ids]
    if tags:
        cases = [c for c in cases if set(tags) & set(c.tags)]
    return cases
