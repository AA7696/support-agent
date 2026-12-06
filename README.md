# Support Agent

A multi-agent customer-support system for a simulated online store. Customer messages go to a
triage agent, which routes them to department managers (Orders, Billing) and their worker
agents. The workers look up real store data and take actions, such as refunds and address
changes, under policies enforced in code. A supervisor checks every reply, and risky actions
pause for a human to approve in a staff dashboard that shows a live trace of every agent step.

Built with LangGraph, FastAPI, Postgres + pgvector, Redis, SQS and Next.js, and deployed on AWS
(ECS Fargate, RDS, ElastiCache) with Terraform.

## Repository layout

| Folder | What it holds |
|---|---|
| `backend/support_agent/` | Python package shared by the API and the worker |
| `backend/support_agent/api/` | FastAPI routes, SSE streams, authentication |
| `backend/support_agent/worker/` | Queue consumer that runs agent graphs |
| `backend/support_agent/agents/` | LangGraph graphs, agents and tools |
| `backend/support_agent/db/` | Database models and sessions |
| `backend/support_agent/policy/` | Policy engine that checks every tool call |
| `store_api/` | Mock online store, a separate service reached only over HTTP |
| `web/` | Next.js store page, chat widget and staff dashboard |
| `evals/` | Test conversations and evaluation scripts |
| `infra/` | Terraform for AWS |
| `docker/` | Config files mounted into local Docker Compose services |
| `docs/` | Progress, learning notes and architectural decisions |

## Local development

Postgres (with pgvector), Redis and a local SQS stand-in (ElasticMQ) run in Docker Compose:

```bash
cp .env.example .env          # connection settings; the defaults work as they are
docker compose up -d --wait   # start all three and wait until they are healthy
docker compose ps             # status
docker compose down           # stop; data is kept in named volumes
docker compose down -v        # stop and delete all local data
```

| Service | From your machine | From another Compose service |
|---|---|---|
| Postgres | `127.0.0.1:5434` | `postgres:5432` |
| Redis | `127.0.0.1:6380` | `redis:6379` |
| SQS (ElasticMQ) | `http://127.0.0.1:9324` | `http://sqs:9324` |

Load the mock store's data (creates the `store` database on first run; safe to repeat):

```bash
cd store_api && uv run store-reset
```

Start the mock store's HTTP API (needs `STORE_API_TOKEN` in `.env`; docs at http://127.0.0.1:8001/docs):

```bash
cd store_api && uv run store-api
```

Create or update the support backend's database schema (safe to repeat; run after every pull):

```bash
cd backend && uv run alembic upgrade head
```

Create a staff login for the dashboard and the API (asks for a password, 12+ characters):

```bash
cd backend && uv run support-create-user --email you@example.com --name "You" --role admin
```

Start the support backend (needs `JWT_SECRET` in `.env`; docs at http://127.0.0.1:8002/docs) or check the worker:

```bash
cd backend && uv run support-api
cd backend && uv run support-worker
```

## Project docs

- [docs/PROGRESS.md](docs/PROGRESS.md): what has been built so far
- [docs/DECISIONS.md](docs/DECISIONS.md): architectural decisions and why
- [docs/LEARNING_NOTES.md](docs/LEARNING_NOTES.md): what each step taught

## Status

Early development. See [docs/PROGRESS.md](docs/PROGRESS.md).
