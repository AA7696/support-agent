"""What a department manager decides, and how it asks the model (Step 4.2).

A manager holds no tools. Each turn it reads the customer's message and its workers'
reports so far and fills in one form: either "delegate this task to that worker" or
"reply to the customer with this text". The graph (departments.py) acts on the form.

Each department has its own form, whose `worker` field lists only that department's
workers, so with structured output the Billing manager can't even name an Orders worker.
A strict schema can't say "worker is required when action is delegate", so a validator
checks that; a form that breaks it fails like a refusal and the case is handed over.
"""

from dataclasses import dataclass, field
from typing import Any, Literal, Protocol, Self

from openai import AsyncOpenAI
from pydantic import BaseModel, Field, model_validator

from support_agent.agents.calls import NOT_MEASURED, CallInfo, CallTimer


class ManagerDecision(BaseModel):
    action: Literal["delegate", "reply"] = Field(
        description=(
            "delegate: a worker must look something up before you can answer. reply: the "
            "reports so far answer the customer, or nothing needs looking up."
        )
    )
    worker: str | None = Field(description="With delegate: which worker. With reply: null.")
    task: str = Field(
        description=(
            "With delegate: the worker's task in one or two sentences, including any order "
            "number the customer gave. With reply: empty."
        )
    )
    reply: str = Field(description="With reply: your reply to the customer. Else empty.")

    @model_validator(mode="after")
    def matches_action(self) -> Self:
        if self.action == "delegate" and not (self.worker and self.task.strip()):
            raise ValueError("delegate needs a worker and a task")
        if self.action == "reply" and not self.reply.strip():
            raise ValueError("reply needs the reply text")
        return self


class OrdersDecision(ManagerDecision):
    worker: Literal["tracking", "order_help", "cancellations"] | None = Field(
        description="With delegate: which worker. With reply: null."
    )


class BillingDecision(ManagerDecision):
    worker: Literal["payments", "refunds", "refund_desk"] | None = Field(
        description="With delegate: which worker. With reply: null."
    )


@dataclass(frozen=True)
class ManagerTurn:
    """One manager decision, for the trace. `decision` is None when the call failed.
    The graph fills in `agent` (e.g. "billing.manager") and `after_steps`: how many agent
    steps had happened before it, so the trace can print everything in order."""

    decision: ManagerDecision | None
    input_tokens: int = 0
    output_tokens: int = 0
    error: str | None = None
    agent: str = ""
    after_steps: int = 0
    call: CallInfo = field(
        default=NOT_MEASURED, compare=False
    )  # when, how long, which model (Step 7.2)


class ManagerModel(Protocol):
    async def decide(
        self, *, instructions: str, messages: list[dict[str, Any]], form: type[ManagerDecision]
    ) -> ManagerTurn: ...


class OpenAIManagerModel:
    """The manager through OpenAI's Responses API with structured output."""

    def __init__(self, client: AsyncOpenAI, model: str):
        self.client = client
        self.model = model

    async def decide(
        self, *, instructions: str, messages: list[dict[str, Any]], form: type[ManagerDecision]
    ) -> ManagerTurn:
        timer = CallTimer()
        response = await self.client.responses.parse(
            model=self.model,
            instructions=instructions,
            input=messages,  # type: ignore[arg-type]  # plain dicts in the documented shape
            text_format=form,
            store=False,
        )
        usage = response.usage
        decision = response.output_parsed  # None if the model refused
        return ManagerTurn(
            decision,
            input_tokens=usage.input_tokens if usage else 0,
            output_tokens=usage.output_tokens if usage else 0,
            error=None if decision else "refused",
            call=timer.info(self.model, usage),
        )
