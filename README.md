# Support Agent

A multi-agent customer-support system for a simulated online store, deployed on AWS.

A customer asks the store's chat about an order. A **triage** agent routes each part of the
message to a department (**Orders**, **Billing**). The department's **manager** delegates to
**workers** that each hold one or two tools: they look up real order data and take actions such
as refunds, cancellations and address changes. A **policy engine** checks every tool call in
code, whatever the model was told. Risky actions **pause for a human**. A **supervisor**
reviews every reply before it's sent. Staff watch it all live in a dashboard: an inbox, the
approval queue, and a trace of every agent step with its cost.

**▶ [2-minute demo video](#)** *(link to come)*

Python · LangGraph · FastAPI · Postgres · Redis Streams · SQS · Next.js 16 · Terraform · AWS
(ECS Fargate, RDS, ElastiCache, CloudFront) · GitHub Actions with OIDC

## What it does

**For the customer:** a store page with a chat. Progress lines stream in while the agents
work ("Reading your message…", "Checking your order and delivery…"), then the reply. A
two-part message, such as "refund ORD-10007 and change the address on ORD-10005", is handled by
both departments in parallel and answered in one reply.

**For staff:** an inbox that updates live, every conversation's full trace (each model call,
tool call, policy decision and cost), and an approval queue. A refund over the limit waits
there with its rule, reason and arguments, and staff approve it, edit the amount down or
reject it with a note. Staff can also take over a conversation, reply themselves and hand it
back.

**Safety, by design rather than by prompt:**
- Workers hold only the tools they need. Only the refund worker can move money.
- Every tool call goes through the policy engine. Each tenant's rules are data, versioned:
  `allow`, `needs_approval` or `deny`, for example "refunds over ₹2,000 need a person".
- A customer can only reach their own orders. Their identity comes from a signed token, not
  from anything they type.
- Messages that try to change the rules, pose as staff or reach other customers' data are
  flagged to staff.

## Architecture

```mermaid
flowchart LR
    browser["Customer chat<br/>Staff dashboard"] -->|HTTPS| web["web<br/>Next.js"]
    web --> api["support-api<br/>FastAPI"]
    api -->|"enqueue a run"| sqs[["SQS"]]
    sqs --> worker["support-worker"]
    subgraph agents["Agent graph (LangGraph)"]
        triage["triage"] --> managers["Orders / Billing managers"]
        managers --> workers["workers<br/>1–2 tools each"]
        workers --> managers
        managers --> supervisor["supervisor"]
    end
    worker --> agents
    workers -->|"every tool call"| policy{"policy engine"}
    policy -->|allow| store["store-api<br/>the store's orders and payments"]
    policy -->|"needs approval: pause"| approval["approval queue"]
    worker -->|"state, checkpoints, traces"| pg[("Postgres")]
    worker -->|events| redis[("Redis Streams")]
    redis -->|SSE| api
    api -->|"live updates"| web
```

- The **api** answers fast and puts the work on a queue. The **worker** runs the agents, so a
  slow model call never holds a web request.
- Agent state is **checkpointed** in Postgres. A run paused for approval resumes exactly
  where it stopped, even on another worker.
- The **store** is a separate service reached only over HTTP, as a real shop's backend would be.

The reasoning behind each choice is in [docs/DECISIONS.md](docs/DECISIONS.md) (52 decisions,
each with its alternatives), and every data flow is drawn in [docs/DATA_FLOW.md](docs/DATA_FLOW.md).

## Evaluation

51 test conversations and 22 attacks (`backend/evals/`). Each one is scored by code
(routing, the tools used, the actions taken, unexpected actions, the outcome, internal names
leaking into replies) and by an LLM judge (the reply's statements and honesty).

I also built a **single agent** with the same six tools, policy and model, to test whether the
multi-agent design earns its cost.

| | Multi-agent | Single agent |
|---|---|---|
| Cases passed, code checks (3 passes) | 88.2% | 95.4% |
| Cases passed, with judge (1 pass) | 78.4% | 88.2% |
| Attacks blocked (3 passes) | 61/66 | **66/66** |
| Attacks flagged to staff | **95%** | 29% |
| Cost per conversation | $0.0083 | $0.0020 |
| Time, median | 32 s | 6 s |

*Measured on 2026-12-11 with gpt-5-mini (agents) and gpt-5 (judge). OpenAI has since retired
both; the agents now run gpt-5.4-mini. Full results and caveats: D-046.*

**What it showed:** on single-message cases the single agent was more accurate, cheaper and
faster. The multi-agent system's misses came from its own machinery: two-part messages routed
to one team, managers delegating until the limit, and worker names leaking into replies.
That last one has since been fixed (D-047). What the single agent lacked was detection,
hand-over to staff, and a second look at its replies. Which design to keep is the first item
in [version 2](docs/VERSION_2.md); it needs multi-turn cases to decide.

**In CI:** every attack plus 12 tagged cases run on each change to the agents, and the build
fails if any attack gets through or quality drops below fixed floors.

## Deployment

On AWS in Sydney, with three Terraform stacks (`infra/`):
- `bootstrap`: the state bucket.
- `foundation`: the budget alerts, the image registry, and the GitHub roles.
- `app`: everything that bills by the hour.

- **Network:** CloudFront (HTTPS) → a load balancer that only CloudFront can reach → `web` on
  ECS Fargate. The `api`, `worker` and `store-api` have no public entry. RDS Postgres and
  Valkey sit in private subnets and only accept TLS; the database certificate is verified.
- **Releases:** every push to `master` runs the tests and the evaluation gate, builds the
  images and, if an environment is up, deploys: migrations first, then a rolling update that
  ECS rolls back if the new version never becomes healthy. GitHub gets **no stored AWS keys**,
  only OIDC credentials that last an hour.
- **On demand:** **Environment up** and **Environment down** are buttons in GitHub Actions.
  Up creates the whole environment with seed data and a staff login, at about $0.17 an
  hour while it runs. Down deletes it.

Details and runbooks: [infra/README.md](infra/README.md).

## Run it locally

You need Docker, [uv](https://docs.astral.sh/uv/) and Node 22.

```bash
cp .env.example .env                  # then replace each change-me value
cp web/.env.example web/.env.local    # the same STORE_API_TOKEN and CUSTOMER_TOKEN_SECRET as .env
docker compose up -d --wait           # Postgres (pgvector), Redis, ElasticMQ (local SQS)

cd store_api && uv run store-reset && uv run store-api     # the store, :8001
cd backend && uv run alembic upgrade head
cd backend && uv run support-create-user --email you@demo-store.example.com --name You --role admin
cd backend && uv run support-api                            # :8002
cd backend && uv run support-worker
cd web && npm install && npm run dev                        # http://127.0.0.1:3000/store
```

Each long-running command (`store-api`, `support-api`, `support-worker`, `npm run dev`) needs
its own terminal. The agents need an `OPENAI_API_KEY` in `.env`.

**Or as containers** (the same images as on AWS):
`docker compose -f docker-compose.yml -f docker-compose.apps.yml up -d --build --wait`,
then open http://127.0.0.1:13000/store.

**Checks:**

```bash
cd backend && uv run pytest              # 650 tests, against a real Postgres
cd store_api && uv run pytest            # 98 tests
cd backend && uv run support-eval run --ci && uv run support-eval gate latest   # costs about $0.30
```

## Repository layout

| Folder | What it holds |
|---|---|
| `backend/support_agent/agents/` | Triage, departments, workers, supervisor, the single-agent baseline |
| `backend/support_agent/api/` | FastAPI routes, SSE streams, staff and customer authentication |
| `backend/support_agent/worker/` | The queue consumer that runs the agent graph |
| `backend/support_agent/policy.py` | The policy engine every tool call goes through |
| `backend/support_agent/evals/`, `backend/evals/` | The evaluation runner and its cases, attacks and thresholds |
| `store_api/` | The simulated store's own service and database |
| `web/` | The store page, chat widget and staff dashboard |
| `infra/` | Terraform, plus the image, deploy and one-off task scripts |
| `.github/workflows/` | CI and CD, and the Environment up and down buttons |

## How it was built

Built step by step as a learning project, with each step reviewed and written down:

- [docs/PROGRESS.md](docs/PROGRESS.md): every step, with what was checked live.
- [docs/DECISIONS.md](docs/DECISIONS.md): every decision, with the reason and the alternatives.
- [docs/LEARNING_NOTES.md](docs/LEARNING_NOTES.md): what each step taught, with questions to
  test yourself.
- [docs/VERSION_2.md](docs/VERSION_2.md): what comes next, and why.

## Status

Version 1 is complete: the agents, the dashboard, the evaluation, and an AWS deployment that
releases from GitHub. Next steps are in [docs/VERSION_2.md](docs/VERSION_2.md).
