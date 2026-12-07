"""The real AgentRunner: the triage graph (Phase 4) against the tenant's own store.

The store's URL and the reference to its token come from the tenant's row (D-030), so
one worker can serve every tenant. The models and limits come from the settings, as in
`support-agent-ask`.
"""

from openai import AsyncOpenAI

from support_agent.agents.hand_loop import AgentResult, OpenAIModel
from support_agent.agents.manager import OpenAIManagerModel
from support_agent.agents.routed_agent import run_routed
from support_agent.agents.store_client import StoreClient, resolve_secret
from support_agent.agents.store_tools import make_tools
from support_agent.agents.supervisor import OpenAISupervisorModel
from support_agent.agents.triage import OpenAITriageModel
from support_agent.config import settings
from support_agent.db.models import Tenant


class GraphRunner:
    def __init__(self, client: AsyncOpenAI):
        self.model = OpenAIModel(client, settings.openai_model)
        self.triage_model = OpenAITriageModel(client, settings.triage_model)
        self.manager_model = OpenAIManagerModel(client, settings.openai_model)
        self.supervisor_model = OpenAISupervisorModel(client, settings.supervisor_model)

    async def __call__(self, question: str, tenant: Tenant) -> AgentResult:
        token = resolve_secret(tenant.store_api_token_ref)
        async with StoreClient(tenant.store_api_url, token) as store:
            return await run_routed(
                question,
                triage_model=self.triage_model,
                manager_model=self.manager_model,
                model=self.model,
                supervisor_model=self.supervisor_model,
                tools=make_tools(store),
                max_steps=settings.agent_max_steps,
                max_delegations=settings.manager_max_delegations,
                max_retries=settings.supervisor_max_retries,
                min_confidence=settings.triage_min_confidence,
            )
