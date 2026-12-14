# Version 2

Version 1 has the hard parts of a multi-agent support system: routing, departments with
their own workers, policies checked in code, human approval, a supervisor, tracing,
evaluation with attack tests, and a deployment that releases itself (D-003). This page is
what comes next, in the order I'd build it, and why.

Effort: **S** a few days · **M** about a week · **L** two weeks or more.

## 1. Settle the architecture question (M)

The 8.3 comparison (D-046) found that a **single agent** with all six tools was more
accurate (95% vs 88% of cases), blocked every attack (66/66 vs 61/66), and was about 4×
cheaper and 5–7× faster than the multi-agent graph. Those were single-message cases on a
small store, which favour one agent. The multi-agent design should pay off with many tools,
long policies and multi-turn conversations, none of which were tested.

**Next:** write multi-turn evaluation cases (item 2 makes them possible), then run both
systems on them. Either keep the graph and fix its weak points (two-part messages routed to
one team, managers hitting the delegation limit), or move to one agent and add what it
lacked: a triage-style flag for suspicious messages, a hand-over tool, and a supervisor pass.

## 2. Conversation history across messages (M)

Today each message is handled on its own. A follow-up like "and what about the other order?"
doesn't see what came before. Pass a bounded window of earlier messages to triage, the
managers and the supervisor. Decide how many, and summarise older ones so the prompt doesn't
grow without limit. (Ticket 33.)

## 3. More departments: Tech and Account (M each)

The plan always had four departments; version 1 built Orders and Billing (D-003). Each new
department is a subgraph with a manager, workers with one or two tools, policy rules and
evaluation cases. The structure doesn't change; this tests whether that's true.

## 4. A knowledge base with pgvector (M)

Postgres already has the pgvector extension enabled, but nothing uses it yet. Store help
articles and the store's policies as embeddings, and give workers a search tool, so answers
to "how long do returns take?" come from documents rather than instructions. Add evaluation
cases that check the answers are grounded in what was retrieved.

## 5. Several stores on one app (L)

Every table already carries `tenant_id`, and every query is filtered by it (D-018, D-025). What's
missing:
- tenant sign-up and an admin screen
- Postgres row-level security, so a forgotten filter can't leak another store's data
- composite foreign keys `(tenant_id, id)`, so the database rejects cross-tenant references

## 6. A policy editor and analytics for staff (M each)

The policy engine reads its rules from a database row (D-038), so an editor only changes that
row; every change gets a new version, already shown on each tool call. Analytics would read
data that's already recorded: the trace spans and their costs, run outcomes, approval waiting
times and hand-over reasons.

## 7. Production hardening on AWS (S each)

The deployment is built to be created and destroyed for testing (D-049, D-051). To keep real
data:
- **Rollback, tested live.** It's configured (the circuit breaker, plus `deploy.sh` failing
  the run) but was never seen working (D-052).
- **Data safety:** a final snapshot on destroy, deletion protection, longer backups, and
  Multi-AZ RDS.
- **Private tasks:** tasks in private subnets behind VPC endpoints or a NAT, instead of public
  IPs. The load balancer then becomes a CloudFront VPC origin.
- **A domain:** Route 53 and an ACM certificate, instead of the `cloudfront.net` name.
- **Alarms:** on 5xx errors, the dead-letter queue's depth, the agents' cost per hour and the
  approval queue's age. Container Insights for the dashboards.
- **A standalone AWS account.** The current one sits in an organization whose rules limit the
  regions (D-048).

## Not planned

- **A JavaScript rewrite of the agents.** LangGraph's Python version is the mature one (D-004).
- **Fine-tuning a model.** The evaluation shows the failures are in routing and instructions,
  not in what the model knows.
