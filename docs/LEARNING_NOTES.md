# Learning notes

What each step taught, in my own words where possible. Each step ends with interview-style questions to test myself.

---

## Planning: multi-agent systems

**When separate agents are worth it.** Split work into agents only when the jobs are truly different: different tools, different permissions, work that can run in parallel, or one agent checking another. Splitting one agent into roles just for show adds cost and failure points.

**Hierarchical (multi-layer) agents.** A manager agent plans and delegates, and worker agents do narrow jobs. In LangGraph each team is a **subgraph** that its parent graph treats as one node.
- Gains: tight permissions, clear structure, easy to add a department.
- Costs: more model calls, a mistake at the top travels down, harder debugging (so tracing is essential).

**Guardrails live in code, not prompts.** The model only *proposes* an action, and code checks it against policy before it runs. A prompt can be talked around; an `if` statement can't.

**Human in the loop.** For risky actions (refunds over a limit), the graph pauses, a person decides, and the graph resumes. This needs the graph's state saved somewhere durable.

**Evaluate against a baseline.** "Multi-agent" is only impressive if it beats a single agent on accuracy, cost or safety, and you can show the numbers.

### Test yourself
1. Give two good reasons and one bad reason to split work into several agents.
2. Why must permission checks be in code rather than in the system prompt?
3. What does a hierarchy of agents cost compared with one agent?

---

## Planning: deployment and cost

**Managed services charge by the hour.** RDS, ElastiCache, the load balancer and running Fargate tasks cost money even with zero users. NAT gateways are a classic surprise cost.

**Infrastructure as code** (Terraform) describes the whole environment in files, so `apply` can rebuild it and `destroy` can remove it. That makes on-demand environments practical.

**Why not Lambda for agents:** a 15-minute limit, awkward streaming, and runs that pause for hours don't fit a function that has to finish quickly.

**Async work pattern:** a web request should return fast. Slow work goes onto a queue, and a separate worker process does it.

### Test yourself
1. Name three AWS resources that cost money even when no one uses the app.
2. Why does an agent run go through a queue instead of running in the API request?
3. What does `terraform destroy` lose, and how do you keep the data?

---

## Planning: multi-tenancy

**Multi-tenant** means one deployment serves several separate customer businesses (tenants) that share code, servers and database, while never seeing each other's data.

| Model | Isolation | Cost to run |
|---|---|---|
| Shared tables + `tenant_id` (chosen) | Enforced by every query, or by Postgres row-level security | Lowest |
| Schema per tenant | Stronger | Migrations run once per tenant |
| Database per tenant | Strongest | Highest |

**Tenant-ready:** design the data model for many tenants (a `tenant_id` everywhere, one filter helper, the tenant taken from the login token) but run only one at first. A schema decision is cheap before the first migration and expensive after.

**Row-level security (RLS):** a Postgres feature where the database itself hides rows from other tenants, so a forgotten `WHERE tenant_id = …` can't leak data. It's a version 2 hardening step.

### Test yourself
1. Why is adding `tenant_id` later harder than adding it now?
2. Where should the current tenant come from: the request body, a URL parameter, or the login token? Why?
3. What does row-level security protect against that a query helper doesn't?

---

## Step 0.1: Repo and folder structure

**Monorepo:** all parts of the project in one git repo, each in its own folder.
- Gains: one commit can change several parts together, and one CI pipeline tests everything.
- Polyrepo (a repo per service) suits separate teams with separate release schedules.
- Monorepo build tools (Nx, Turborepo, Bazel) matter only at large scale.

**One codebase, two processes:** `api` and `worker` share models and agent code, so they are one Python package with two entry points. `store_api` stays separate because it stands in for an outside system and must only be reached over HTTP.

**`.gitignore` groups and why each exists:**
- **Secrets** (`.env`, but `!.env.example` is kept): real keys never enter git history. History is permanent, so a leaked key must be rotated, not just deleted. `.env.example` lists the setting *names* so others know what to fill in.
- **Generated files** (`__pycache__/`, `.venv/`, `node_modules/`, `.next/`): they can be rebuilt from source and the lockfile, they are large, and they differ between machines.
- **Terraform state** (`*.tfstate`, `.terraform/`) and variable files (`*.tfvars`): state is Terraform's record of what exists in AWS, and it can contain secrets such as database passwords in plain text. In a team it lives in a remote backend (an S3 bucket with locking), never in git.
- **Machine-specific settings** (`.claude/settings.local.json`): they contain paths that only work on one PC.

**`.gitkeep`:** git tracks files, not folders, so an empty folder disappears from the repo. An empty placeholder file keeps it. The name is a convention, not a git feature.

**uv:** one tool for Python versions, virtual environments and dependencies.
- `pyproject.toml` lists what you depend on, e.g. `fastapi>=0.115`.
- `uv.lock` records the exact versions installed, so every machine, CI run and Docker image gets the same ones.
- Compared with pip + `requirements.txt`: pip has no real lockfile unless you pin every version by hand, and it's much slower.

### Test yourself
1. When would you choose a polyrepo over a monorepo?
2. Why should store_api never be imported by the agent code?
3. Why must Terraform state files never be committed to git, and where do they live instead?
4. What is the difference between `pyproject.toml` and `uv.lock`? Which one do you edit by hand?
5. You accidentally committed `.env` with your OpenAI key and then deleted it in the next commit. Are you safe? What do you do?
