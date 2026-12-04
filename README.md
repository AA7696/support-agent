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
| `docs/` | Progress, learning notes and architectural decisions |

## Project docs

- [docs/PROGRESS.md](docs/PROGRESS.md): what has been built so far
- [docs/DECISIONS.md](docs/DECISIONS.md): architectural decisions and why
- [docs/LEARNING_NOTES.md](docs/LEARNING_NOTES.md): what each step taught

## Status

Early development. See [docs/PROGRESS.md](docs/PROGRESS.md).
