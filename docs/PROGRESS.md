# Progress

What has been done so far, step by step. Updated after each step is reviewed.

Status key: ✅ done · 🔄 in progress · ⏳ not started

## Current step

**Step 8.1: Test conversations and measures** ⏳. Next up: a set of test conversations and the measures to score the agents on. (Step 7.3's logged-in browser checks are with the owner; see its row.)

## Planning (finished 2026-12-04)

- ✅ Picked the project: a multi-agent customer-support system for a simulated online store
- ✅ Designed the agent hierarchy: triage → department managers → worker agents → supervisor and human approval
- ✅ Chose the stack and the AWS deployment (see [DECISIONS.md](DECISIONS.md))
- ✅ Drew the high-level architecture diagram: https://claude.ai/artifact/UUv8a9EaMDf8YF7dVq3zQ5
- ✅ Brainstormed the dashboard screens (open questions are kept for Phase 7)
- ✅ Broke the project into 10 phases

## Tooling (set up 2026-12-05)

- ✅ Matt Pocock skills: local markdown issues under `.scratch/`, default triage labels, single-context domain docs (`docs/agents/`, `CLAUDE.md`)
- ✅ graphify: CLAUDE.md rules, project skill in `.claude/skills/graphify`, Claude Code hooks in `.claude/settings.local.json`
- ✅ `git init` (branch `master`) and graphify git hooks (post-commit, post-checkout, post-merge, post-rewrite) plus merge driver
- ⏳ First graph build: once there is code to index
- ✅ Every step added to the local issue tracker as one ticket each (32 tickets, with blocking edges), in `.scratch/mvp-roadmap/` (not in git)

## Roadmap

| Phase | Step | Status | Date done |
|---|---|---|---|
| 0. Setup | 0.1 Repo and folder structure (folders, `.gitignore`, README, `.env.example`, uv chosen, first commit) | ✅ | 2026-12-05 |
| | 0.2 Local services with Docker Compose (Postgres 17 + pgvector, Redis, ElasticMQ for SQS; volumes, health checks, `.env.example`, LF line endings) | ✅ | 2026-12-05 |
| 1. Mock store | 1.1 Store data model and seed data (first uv project, separate `store` database, 6 tables, 12 story orders + 40 filler, `uv run store-reset`) | ✅ | 2026-12-05 |
| | 1.2 store-api endpoints (FastAPI on port 8001, bearer token, 4 read + 3 action endpoints, one error shape, idempotent refunds with row locks) | ✅ | 2026-12-05 |
| | 1.3 Tests (96 pytest tests on a real `store_test` database, rollback per test, threaded race tests, 97% coverage) | ✅ | 2026-12-05 |
| 2. Backend foundation | 2.1 FastAPI app and database models (async SQLAlchemy, 7 tenant-scoped tables, automatic tenant filter, live/ready health checks, worker entry point, 42 tests) | ✅ | 2026-12-05 |
| | 2.2 Alembic migrations (sync `env.py`, 3 revisions: pgvector, 7 tables, `demo-store` tenant; tests built from migrations, stairway and drift tests, 49 tests) | ✅ | 2026-12-06 |
| | 2.3 Logins and roles (Argon2id passwords, HS256 JWT carrying the tenant, permission-based roles, `/auth/login`, `/auth/me`, `/conversations`, `support-create-user`, 121 tests) | ✅ | 2026-12-06 |
| 3. First agent | 3.1 Tool calling with the raw OpenAI API (hand-written loop on the Responses API, 2 strict-schema tools over fake orders, step limit, trace, `support-agent-ask`, 146 offline tests + 1 live) | ✅ | 2026-12-06 |
| | 3.2 The same agent in LangGraph (`StateGraph` with an agent node, a tools node and conditional edges, reducers, own step limit with `recursion_limit` as backstop, `--engine graph`, `--show-graph` Mermaid, identical results to 3.1 on 12 scenarios, 168 offline tests + 2 live) | ✅ | 2026-12-06 |
| | 3.3 Tools that call store-api (async `httpx2` client with timeouts and one connect retry, 404 vs unavailable, token resolved from the tenant's reference, 3 read-only tools plus policies, replies in rupees and Indian dates without contact details, fake store-api for tests, 202 offline tests + 3 against the running store) | ✅ | 2026-12-06 |
| 4. Multi-layer agents | 4.1 Triage and routing (structured output with a Pydantic `Triage` form, `orders`/`billing`/`other`, a conditional edge to Orders, Billing or escalation, confidence threshold 0.7, departments with their own tools, triage on gpt-5-mini after nano misrouted live, 233 offline tests + 5 live/store) | ✅ | 2026-12-06 |
| | 4.2 Managers and workers as subgraphs (each department a compiled subgraph sharing `question` and `result` with triage; a tool-less manager fills in a per-department delegate-or-reply form; 4 workers with 2 tools each, seeing only their task; delegation cap 3; labelled trace; refunds worker moved to `track_shipment` after a live gap, 257 offline tests + 6 live/store) | ✅ | 2026-12-07 |
| | 4.3 Parallel branches and merging (triage lists 1–3 requests, `plan()` groups parts by department, `Send` fans out one branch per department, `department_results` with a list reducer, `merge` passes one reply through or combines several in one call, run times in the trace, sharper category wording after a live misroute, 276 offline tests + 7 live/store) | ✅ | 2026-12-07 |
| | 4.4 Supervisor (gpt-5-mini judge after `merge`, grounded in every tool result; a `Verdict` form approve/retry/escalate with problems by check and department; a retry re-runs only the departments at fault with the critique, or only the merge; capped at 2 retries, then `review_limit`; fails closed; rounds in the trace, 302 offline tests + 9 live/store) | ✅ | 2026-12-07 |
| 5. Async and live updates | 5.1 SQS queue and worker process (`POST /public/{slug}/messages` saves the message and a queued run, commits, sends an ids-only job with boto3 and returns 202; `support-worker` long-polls, claims the run with a compare-and-set, runs the triage graph against the tenant's store, saves one reply per run (unique `messages.agent_run_id`, new migration) and deletes the job; failures are delivered again, the 3rd failure marks the run failed and the job lands in the DLQ; graceful Ctrl+C; 343 offline tests incl. 4 on the real ElasticMQ, end-to-end live run in 26 s) | ✅ | 2026-12-07 |
| | 5.2 Saving agent state to Postgres (`AsyncPostgresSaver` on a psycopg pool; one thread per run, `tenant:{t}:run:{r}`; the library's tables made by an Alembic migration; allowlisted serializer, OpenAI items stored as dicts; `durability="sync"`; the worker resumes a reclaimed run from its last checkpoint and counts it in `agent_runs.resumes`; `GET /conversations/{id}/steps`; 359 offline tests; live: worker killed mid-run, a second worker resumed it without rerunning triage) | ✅ | 2026-12-07 |
| | 5.3 Redis Streams and SSE (one Redis stream per conversation instead of pub/sub, so reconnects catch up; the worker publishes `run`, `step` and `reply` events, best effort; `run_routed` streams with `astream(updates, subgraphs)` and an `on_step` callback; `GET /conversations/{id}/events` with FastAPI's built-in SSE, `Last-Event-ID` replay, 15 s pings, no database connection held; 378 offline tests incl. real Redis and a real uvicorn server; live: steps seen as they happened, a reconnect lost and repeated nothing, an idle stream stayed open 76 s) | ✅ | 2026-12-07 |
| 6. Safety | 6.1 Policy engine (`run_tool` asks a required `policy` before every call; pure `check()` → allow / deny / needs_approval with the deciding rule; per-tenant `PolicyRules` in a new `policies` table, demo-store seeded with ₹2,000 and 30 days; facts fetched from the store, fail closed; `cancel_order` and `issue_refund` with an idempotency key per run and order, on new `cancellations` and `refund_desk` workers; every decision a `tool_calls` row with rule and rules version; 435 offline tests; live: ₹699 refunded, ₹4,999 held for approval, a window changed only in the database refused the next refund) | ✅ | 2026-12-07 |
| | 6.2 Human approval with pause and resume (`needs_approval` pauses the worker's run with a LangGraph `interrupt()` and opens a row in the new `approvals` table, safe to repeat when the node re-runs; run `waiting_approval`, conversation `needs_approval`, a holding reply; `GET /approvals` and `POST /approvals/{id}/decision` (approve, edit a refund downward, reject with a note) record who decided; the last decision queues the run and the worker resumes it with `Command(resume=…)`; parallel pauses decided one at a time; the supervisor's stale "nobody can change anything" rule fixed; 465 offline tests; live: ₹4,999 and ₹2,999 refunds approved and refunded once, a rejection explained to the customer, viewer 403, second decision 409) | ✅ | 2026-12-07 |
| | 6.3 Identity checks and prompt-injection defences (customer tokens signed by the shop's site: JWT HS256, `aud="customer"`, per-tenant secret reference, `support-customer-token` to mint one; messages without a valid token get 401; every order tool checks in code that the order is the customer's, reads included, and someone else's order reads exactly like a missing one; prompts treat messages and tool results as data; triage `suspicious` plus a keyword backstop flag messages for staff, and every action in a flagged run needs approval; `GET /conversations?flagged=true`; 517 offline tests; live: four attacks with the real model changed nothing, bad tokens 401, someone else's cancel denied `not_your_order`, the ₹50,000 injection flagged and paused) | ✅ | 2026-12-08 |
| 7. Frontend | 7.1 Store page and chat widget (Next.js 16 app in `web/` with Cache Components and Tailwind; a mock "Log in as…" with a signed httpOnly cookie; products from the new store-api `GET /products` and the customer's orders, read on the server with the store token; the chat widget, a client component around a pure reducer, talks only to same-site route handlers that mint the customer token and pass requests and the SSE stream on to support-api; new customer routes `GET /public/{slug}/conversations/{id}` and `/events`, a filtered stream with no flags and steps turned into sentences, once per run; 525 backend and 98 store tests; live through the proxy: progress lines then the reply, a reconnect resumed after `Last-Event-ID`, another customer's conversation 404, someone else's order refused, a flag kept off the customer's stream, no secret in the page, stream or bundle) | ✅ | 2026-12-08 |
| | 7.2 Inbox and conversation trace view (staff login as a Server Action keeping support-api's JWT in an httpOnly cookie, `proxy.ts` redirecting logged-out visitors; the worker saves every run's trace to the new `trace_spans` table: layers, model calls with timing, tokens and cost, tool calls with the policy decision, priced from `MODEL_PRICES`; model wrappers and `run_tool` now time each call; a tenant-wide inbox stream and `GET /conversations/events`; `GET /conversations?status=…` with a `flagged` field per row and `GET /conversations/{id}/trace`; the inbox with five tabs and the conversation page with chat beside a waterfall trace, both refreshed live; 542 backend tests; live: a real run traced end to end with costs adding up to $0.0064, inbox events message → started → reply → answered, logged-out and forged-cookie visits sent to `/login`) | ✅ | 2026-12-08 |
| | 7.3 Approval queue and take over (`/dashboard/approvals`: each paused action with its policy rule, reason, arguments and waiting time; approve, edit a refund down, reject with a note; the same card on the conversation page; `actions:approve` renamed `conversations:handle`; new `take-over`, `messages`, `hand-back` and `resolve` routes that lock the conversation row, 409 `conversation_taken` with the owner's name; system and staff messages published as a new `message` event, reaching the customer's chat with first names only; a run that finishes after a takeover keeps its answer in the new `agent_runs.unsent_reply` instead of posting it; hand back queues a run only for an unanswered customer; "Unclaimed" in the inbox; decisions wait for the server, staff replies are optimistic with `useOptimistic`; 565 backend tests incl. two real-connection race tests that fail without the lock; logged-out checks live; the logged-in browser checks are the owner's) | ✅ | 2026-12-08 |
| 8. Evaluation | 8.1 Test conversations and measures | ⏳ | |
| | 8.2 Attack tests | ⏳ | |
| | 8.3 Multi-agent vs single agent, CI gate | ⏳ | |
| 9. AWS | 9.1 Terraform basics and budget alerts | ⏳ | |
| | 9.2 Network, RDS, ElastiCache, SQS | ⏳ | |
| | 9.3 ECS Fargate, load balancer, DNS | ⏳ | |
| | 9.4 CI/CD with OIDC, apply and destroy | ⏳ | |
| 10. Polish | README, demo video, version 2 ideas | ⏳ | |
