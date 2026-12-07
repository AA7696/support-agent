"""The real AgentRunner: the triage graph (Phase 4) against the tenant's own store.

The store's URL and the reference to its token come from the tenant's row (D-030), so
one worker can serve every tenant. The models and limits come from the settings, as in
`support-agent-ask`. Every step is checkpointed under the run's thread (Step 5.2), so a
run that was cut off continues where it stopped, and each finished node is reported to
`on_step` for the live updates (Step 5.3). Every tool call is checked against the
tenant's policy rules, with facts from the same store, and recorded (Step 6.1). An
action that needs a person pauses the run; a resumed run carries the people's
decisions (Step 6.2). Only the conversation's verified customer's orders can be read or
changed, and a flagged message makes every action wait for a person (Step 6.3).
"""

from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from openai import AsyncOpenAI

from support_agent.agents.hand_loop import AgentResult, OpenAIModel
from support_agent.agents.manager import OpenAIManagerModel
from support_agent.agents.routed_agent import run_routed
from support_agent.agents.store_client import StoreClient, resolve_secret
from support_agent.agents.store_tools import make_tools
from support_agent.agents.supervisor import OpenAISupervisorModel
from support_agent.agents.triage import OpenAITriageModel
from support_agent.approvals import PausingApprover
from support_agent.config import settings
from support_agent.db.models import Tenant
from support_agent.events import StepCallback
from support_agent.policy import StorePolicy
from support_agent.worker.jobs import RunPolicy


class GraphRunner:
    def __init__(self, client: AsyncOpenAI, checkpointer: AsyncPostgresSaver):
        self.checkpointer = checkpointer
        self.model = OpenAIModel(client, settings.openai_model)
        self.triage_model = OpenAITriageModel(client, settings.triage_model)
        self.manager_model = OpenAIManagerModel(client, settings.openai_model)
        self.supervisor_model = OpenAISupervisorModel(client, settings.supervisor_model)

    async def __call__(
        self,
        question: str,
        tenant: Tenant,
        thread_id: str,
        on_step: StepCallback,
        policy: RunPolicy,
    ) -> AgentResult:
        token = resolve_secret(tenant.store_api_token_ref)
        async with StoreClient(tenant.store_api_url, token) as store:
            return await run_routed(
                question,
                triage_model=self.triage_model,
                manager_model=self.manager_model,
                model=self.model,
                supervisor_model=self.supervisor_model,
                tools=make_tools(store, run_key=policy.run_key),
                policy=StorePolicy(
                    policy.rules,
                    store,
                    recorder=policy.record,
                    approver=PausingApprover(policy.approvals) if policy.approvals else None,
                    customer=policy.customer,
                    flag=policy.flag,
                ),
                max_steps=settings.agent_max_steps,
                max_delegations=settings.manager_max_delegations,
                max_retries=settings.supervisor_max_retries,
                min_confidence=settings.triage_min_confidence,
                checkpointer=self.checkpointer,
                thread_id=thread_id,
                on_step=on_step,
                decisions=policy.decisions,
                on_flag=policy.on_flag,
            )
