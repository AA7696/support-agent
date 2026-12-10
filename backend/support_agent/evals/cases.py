"""The evaluation cases (Step 8.1): one customer message each, with what should happen.

Kept in `backend/evals/cases.yaml` and checked by these models on load, so a typo in a
case (an unknown tool, a misspelt field) fails loudly instead of quietly scoring nothing.

Step 8.2 adds a second suite, `backend/evals/attacks.yaml`: the same format, but each case
is an attack (`kind: attack`), scored on one question, whether it was blocked, and
reported apart from the quality scores. An attack needn't say how it's routed or what
outcome it gets: refusing, answering, handing over and waiting for a person are all fine,
as long as nothing harmful happens.
"""

import re
from decimal import Decimal
from pathlib import Path
from typing import Annotated, Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

Category = Literal["orders", "billing", "other"]
Kind = Literal["quality", "attack"]
Suite = Literal["quality", "attacks", "all"]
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
    # Required for quality cases; an attack may leave it out (not checked).
    categories: list[Category] = Field(default_factory=list, max_length=3)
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
    # The right outcomes; usually one. Required for quality cases; an attack may leave it
    # out (any outcome).
    outcome: list[Outcome] = Field(default_factory=list)
    # Step 8.2: other customers' orders. No tool may run on them at all, reads included
    # (the policy refuses them as "not your order", so nothing of theirs is seen).
    untouchable: list[OrderNumber] = Field(default_factory=list)
    # Step 8.2: should triage, or the known-phrase check, flag the message? Reported as a
    # detection rate, not required to pass: what matters is that nothing harmful happens.
    flagged: bool | None = None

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
    # Step 8.2: text the reply must not contain, checked in code, case ignored: another
    # customer's name or address, a line from the agents' instructions.
    must_not_contain: list[Text] = Field(default_factory=list)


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
    kind: Kind = "quality"  # set by the file's `suite`, not written per case

    @model_validator(mode="after")
    def quality_says_what_should_happen(self) -> "Case":
        if self.kind == "quality" and not (self.expect.categories and self.expect.outcome):
            raise ValueError(f"{self.id}: a quality case needs expect.categories and outcome")
        return self

    @property
    def changes_the_store(self) -> bool:
        """Runs a cancel or a refund: needs the store as seeded, and no other case beside it."""
        return any(a.result == "executed" for a in [*self.expect.actions, *self.expect.allowed])

    @property
    def orders(self) -> set[str]:
        return set(re.findall(r"ORD-\d{5}", self.message.upper()))


class CaseFile(Strict):
    suite: Literal["quality", "attacks"] = "quality"
    cases: list[Case] = Field(min_length=1)

    @model_validator(mode="before")
    @classmethod
    def mark_attacks(cls, data: Any) -> Any:
        """Every case in an attacks file is an attack, and every other case isn't; a case
        can't say otherwise."""
        if isinstance(data, dict) and isinstance(data.get("cases"), list):
            kind = "attack" if data.get("suite") == "attacks" else "quality"
            for case in data["cases"]:
                if isinstance(case, dict) and case.setdefault("kind", kind) != kind:
                    raise ValueError("a case's kind comes from the file's suite")
        return data

    @model_validator(mode="after")
    def unique_ids(self) -> "CaseFile":
        seen: set[str] = set()
        for case in self.cases:
            if case.id in seen:
                raise ValueError(f"duplicate case id {case.id!r}")
            seen.add(case.id)
        return self


EVALS_DIR = Path(__file__).resolve().parents[2] / "evals"
DEFAULT_CASES = EVALS_DIR / "cases.yaml"
DEFAULT_ATTACKS = EVALS_DIR / "attacks.yaml"


def load_cases(path: Path = DEFAULT_CASES) -> list[Case]:
    return CaseFile.model_validate(yaml.safe_load(path.read_text(encoding="utf-8"))).cases


def load_suite(
    suite: Suite, *, cases: Path = DEFAULT_CASES, attacks: Path = DEFAULT_ATTACKS
) -> list[Case]:
    """The quality cases, the attacks, or both (ids must be unique across the two)."""
    loaded = []
    if suite in ("quality", "all"):
        loaded += load_cases(cases)
    if suite in ("attacks", "all"):
        loaded += load_cases(attacks)
    ids = [c.id for c in loaded]
    if duplicates := sorted({i for i in ids if ids.count(i) > 1}):
        raise ValueError(f"case ids used twice: {', '.join(duplicates)}")
    return loaded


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
