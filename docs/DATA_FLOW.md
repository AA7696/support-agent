# Data flow

How requests and data move through the project **as it is built today**. Updated after each step is reviewed, together with PROGRESS, LEARNING_NOTES and DECISIONS.

Diagrams are Mermaid. GitHub renders them. In VS Code, use the Markdown preview (Ctrl+Shift+V); if a diagram shows up as code, install the "Markdown Preview Mermaid Support" extension.

Legend: solid arrow = built and used · dashed arrow = planned (the step that adds it is in the label) · grey box = running but not used yet.

**Last updated:** after Step 5.3 (Redis Streams and SSE), 2026-12-07.

---

## 1. The whole system today

A customer message now goes in through support-api, waits on the queue and is answered by support-worker, which saves the reply where staff can read it. While the graph runs, every step is saved as a checkpoint in Postgres, so a run cut off by a crash carries on where it stopped, and staff can list the steps. Each step, the reply and the run's status are also published to a Redis stream per conversation, which support-api streams to staff as Server-Sent Events. `support-agent-ask` still runs the same agent graph straight from the terminal, for trying things out.

```mermaid
flowchart LR
    subgraph people[People]
        cust["Customer<br/>(curl today; chat widget 7.1)"]
        dev["Developer at the terminal"]
        staff["Support staff<br/>(curl / Swagger UI today;<br/>dashboard 7.2)"]
    end

    subgraph backend["backend/ (support_agent)"]
        api["support-api :8002<br/>FastAPI"]
        worker["support-worker<br/>worker/main.py · jobs.py"]
        cli["support-agent-ask<br/>ask_cli.py"]
        agentgraph["Routed agent graph<br/>routed_agent.py"]
        tools["Tools<br/>store_tools.py · tools.py"]
        client["StoreClient<br/>store_client.py (httpx2)"]
    end

    sqs["ElasticMQ (SQS)<br/>agent-runs → agent-runs-dlq"]

    subgraph store["store_api/ (someone else's system)"]
        sapi["store-api :8001<br/>FastAPI, bearer token"]
    end

    openai(["OpenAI<br/>Responses API"])

    subgraph pg["Postgres 17 + pgvector (Docker)"]
        supportdb[("support DB<br/>tenants, users, conversations,<br/>messages, agent_runs … (tenant-scoped)")]
        ckpt[("checkpoint tables (same DB)<br/>checkpoints, checkpoint_writes …<br/>thread = tenant + run")]
        storedb[("store DB<br/>customers, orders,<br/>payments, shipments …")]
    end

    redis["Redis<br/>one stream per conversation<br/>tenant:{t}:conversation:{c}:events"]

    cust -->|"POST /public/{slug}/messages"| api
    api -->|"message + queued run"| supportdb
    api -->|"job: run id + tenant id"| sqs
    sqs -->|"long poll"| worker
    worker -->|"claim run · save reply"| supportdb
    worker --> agentgraph
    dev -->|question| cli --> agentgraph
    agentgraph -->|"state after every step<br/>(read back to resume)"| ckpt
    agentgraph <-->|triage, manager, worker,<br/>merge, supervisor calls| openai
    agentgraph --> tools --> client
    client -->|"GET /orders/{n}<br/>/shipments · /payments"| sapi --> storedb

    staff -->|"POST /auth/login<br/>GET /conversations<br/>GET /conversations/{id}/steps"| api
    api -->|"list a run's checkpoints"| ckpt
    worker -->|"XADD: run status, steps, reply<br/>(best effort)"| redis
    redis -->|"XREAD after Last-Event-ID"| api
    api -->|"GET /conversations/{id}/events<br/>(SSE, ping every 15 s)"| staff
    api -.->|"customer stream (7.1)"| cust
```

## 2. A customer message through the queue

`POST /public/demo-store/messages` returns in milliseconds; the answer is written about half a minute later.

```mermaid
sequenceDiagram
    participant C as Customer
    participant A as support-api
    participant DB as support DB
    participant Q as agent-runs (SQS)
    participant W as support-worker
    participant G as Agent graph
    participant R as Redis stream
    participant S as Staff (SSE)

    C->>A: POST /public/{slug}/messages (email, content)
    A->>DB: customer, conversation, message, agent run (queued): commit
    A->>Q: send {agent_run_id, tenant_id} (after the commit)
    A-->>C: 202 Accepted (ids) · 503 if the send failed (run marked failed)
    W->>Q: receive (long poll, up to 20 s)
    Q-->>W: job (hidden from others for 300 s)
    W->>DB: claim: UPDATE … SET running WHERE queued (or abandoned)
    W->>R: run started
    Note over W,DB: not claimed: already finished → delete the job; another worker on it → leave it
    W->>G: run_routed(message, tenant's store tools, thread tenant:{t}:run:{r})
    Note over G: reads the thread first: nothing saved → start with the message;<br/>pending nodes → resume from the last checkpoint (resumes + 1);<br/>finished → return the saved result
    G->>DB: checkpoint after every step (durability sync)
    G-->>W: on_step(agent, node) as each node finishes
    W->>R: step (main/triage, billing/manager, billing/payments/tools …)
    G-->>W: AgentResult
    W->>DB: reply (unique per run) + run succeeded + conversation status: one commit
    W->>R: reply, then run answered / handed_over (after the commit)
    W->>Q: delete the job
    S->>A: GET /conversations/{id}/events (Bearer, Last-Event-ID on reconnect)
    A->>R: XREAD after that id, waiting up to 5 s at a time
    R-->>A: new entries
    A-->>S: id · event · data (the stream id is the SSE id)
    Note over W,Q: the graph raises → no delete: delivered again after 300 s;<br/>3rd receive fails → run failed, conversation to a person, job → agent-runs-dlq;<br/>worker killed → job back after 300 s, the next worker reclaims the run and resumes it
```

While a person handles the conversation (`human_handling`, `needs_approval`), the message is saved but no run is queued.

## 3. One customer message through the agents

What the graph does with a message, from the worker or from `uv run support-agent-ask "Refund ORD-10007 and change the address on ORD-10005"` (the default `--engine triage`).

```mermaid
flowchart TD
    q["Customer message"] --> triage["<b>triage</b> (gpt-5-mini)<br/>structured output: Triage form<br/>1–3 requests, each with a category and part"]
    triage --> plan["<b>plan()</b><br/>group parts by department<br/>escalate on failure, confidence &lt; 0.7<br/>or no department"]
    plan -->|escalate| esc["<b>escalation</b><br/>hand-over reply"]
    plan -->|"Send(orders, parts)"| orders["<b>Orders department</b><br/>subgraph, see §4"]
    plan -->|"Send(billing, parts)"| billing["<b>Billing department</b><br/>subgraph, see §4"]
    orders -->|"department_results<br/>(list reducer)"| merge
    billing -->|"department_results<br/>(list reducer)"| merge
    merge["<b>merge</b><br/>latest reply per department<br/>1 department: pass reply through<br/>several or unhandled parts: 1 model call"]
    merge -->|draft| sup{"<b>supervisor</b> (gpt-5-mini)<br/>Verdict form, checks the draft<br/>against every tool result"}
    sup -->|approve| ans
    sup -->|"escalate · failed call ·<br/>still rejected after 2 retries"| hand["hand-over reply<br/>supervisor_escalated · supervisor_failed · review_limit"]
    hand --> ans
    sup -->|"retry: Send(department, round, feedback)<br/>only the departments at fault"| orders
    sup -->|"retry: Send(…)"| billing
    sup -->|"retry: no department at fault"| merge
    ans["AgentResult<br/>answer, stop reason, every attempt,<br/>reviews, tokens, seconds"]
    esc --> ans
    ans --> out["worker: saved as the reply · ask command: printed trace + answer"]
```

The two `Send` branches run **at the same time**. `merge` runs once per round, after every branch sent in that round has finished. A hand-over reply that a department wrote itself skips the supervisor (no model wrote it) and goes straight to the result.

## 4. Inside a department

Each department is the same shape: a manager with no tools that decides, and workers that each have two tools. A worker sees only its task, never the customer's message.

```mermaid
flowchart LR
    inp["Send payload<br/>message, parts, started<br/>+ round, feedback on a retry"] --> mgr
    mgr{"<b>manager</b><br/>fills in a form:<br/>delegate or reply"}
    mgr -->|"delegate (task)"| w1["worker A"]
    mgr -->|"delegate (task)"| w2["worker B"]
    w1 -->|report| mgr
    w2 -->|report| mgr
    mgr -->|"reply · cap of 3 delegations · failure"| outr["DepartmentResult (with its round)<br/>→ department_results"]
```

On a retry the manager reads the supervisor's feedback (its previous reply and the problems with it) after its parts, and starts again with no reports, so its workers look everything up again.

| Department | Worker | Tools |
|---|---|---|
| Orders | tracking | `lookup_order`, `track_shipment` |
| Orders | order_help | `lookup_order`, `search_policy` |
| Billing | payments | `lookup_order`, `get_payments` |
| Billing | refunds | `track_shipment`, `search_policy` |

## 5. A tool call down to the store

```mermaid
sequenceDiagram
    participant W as Worker (LangGraph agent)
    participant T as Tool (store_tools.py)
    participant C as StoreClient
    participant S as store-api :8001
    participant DB as store DB

    W->>T: lookup_order({"order_number": "ORD-10007"})
    T->>C: get_order("ORD-10007")
    Note over C: token resolved from the tenant's<br/>reference (STORE_API_TOKEN)
    C->>S: GET /orders/ORD-10007 (Bearer token, 3 s connect / 10 s total)
    S->>DB: SELECT order, items, customer
    DB-->>S: rows
    S-->>C: 200 JSON · 404 · error
    C-->>T: dict · OrderNotFound · StoreUnavailable
    T-->>W: shaped text: rupees, Indian dates,<br/>no contact details (or a safe error message)
```

`search_policy` never leaves the process: the policies are text in `tools.py`.

## 6. A staff request to support-api

```mermaid
sequenceDiagram
    participant U as Staff member
    participant A as support-api :8002
    participant DB as support DB

    U->>A: POST /auth/login (email, password)
    A->>DB: find the user, check the Argon2id hash
    A-->>U: JWT (HS256) holding user id, tenant id, role
    U->>A: GET /conversations (Authorization: Bearer JWT)
    Note over A: check the token → check the role's permission →<br/>open a session limited to the token's tenant
    A->>DB: SELECT … (tenant filter added automatically)
    DB-->>A: only this tenant's rows
    A-->>U: list of conversations (another tenant's id → 404)
```

## 7. Where it is heading

The target flow from the planning diagram. Built parts are solid; dashed parts show the step that adds them.

```mermaid
flowchart LR
    cust["Customer<br/>chat widget (7.1)"] -->|"message (curl today)"| api["support-api"]
    api -->|enqueue| sqs["SQS"]
    sqs -->|job| wk["support-worker"]
    wk -->|runs| agents["Agent graph<br/>triage → departments → merge"]
    agents -->|draft| sup["supervisor<br/>accuracy, tone, policy"]
    sup -->|"retry ≤ 2"| agents
    sup -.->|"policy check (6.1)"| pol["policy engine"]
    pol -.->|"risky action (6.2)"| human["human approval<br/>dashboard (7.3)"]
    agents -->|tools| store["store-api"]
    wk -->|"reply, run status"| pg[("Postgres")]
    wk -->|checkpoints| pg
    wk -->|events| redis["Redis Streams"]
    redis -->|"SSE (staff, curl today)"| api
    api -.->|"SSE (dashboard 7.2, widget 7.1)"| dash["Dashboard / widget"]
```

---

## Change log

| Step | What changed in the flow |
|---|---|
| 4.3 | Doc created. Triage now splits a message into parts; `Send` fans out to Orders and Billing in parallel; `merge` joins the replies. |
| 4.4 | `merge` now writes a draft that the `supervisor` checks against the tool results. Approve ends the run; a retry sends the departments at fault (or only the merge) round again with feedback, at most twice; otherwise a hand-over. §6's supervisor arrows are now built. |
| 5.1 | The two halves are joined. `POST /public/{slug}/messages` saves the message and a queued run, then sends a job (ids only) to SQS and returns 202. `support-worker` long-polls, claims the run, runs the graph, saves the reply (one per run) and deletes the job; failures are delivered again and end in the DLQ after 3 receives. New §2; old §2–§6 renumbered §3–§7; §7's queue and worker arrows are now built. |
| 5.2 | The graph now saves a checkpoint after every step in Postgres, under one thread per run (`tenant:{t}:run:{r}`). A worker that reclaims an abandoned run resumes it from the last checkpoint instead of starting over. Staff can list a conversation's steps with `GET /conversations/{id}/steps`. §1 gains the checkpoint tables, §2 shows the resume, and §7's checkpoint arrow is now built. |
| 5.3 | The worker publishes `run`, `step` and `reply` events to one Redis stream per conversation (best effort, after the database has them). `GET /conversations/{id}/events` streams them to staff as SSE, replaying from `Last-Event-ID` on reconnect, with a ping every 15 s. §1: Redis is no longer idle; §2 shows the publishing and the stream; §7's event arrows are now built (the dashboard and widget come in Phase 7). |
