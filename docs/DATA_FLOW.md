# Data flow

How requests and data move through the project **as it is built today**. Updated after each step is reviewed, together with PROGRESS, LEARNING_NOTES and DECISIONS.

Diagrams are Mermaid. GitHub renders them. In VS Code, use the Markdown preview (Ctrl+Shift+V); if a diagram shows up as code, install the "Markdown Preview Mermaid Support" extension.

Legend: solid arrow = built and used · dashed arrow = planned (the step that adds it is in the label) · grey box = running but not used yet.

**Last updated:** after Step 4.4 (supervisor), 2026-12-07.

---

## 1. The whole system today

There are two separate ways in. Nothing connects them yet: a customer's question never becomes a stored conversation. Step 5.1 joins them through the queue.

```mermaid
flowchart LR
    subgraph people[People]
        dev["Developer at the terminal<br/>(stands in for the customer)"]
        staff["Support staff<br/>(curl / Swagger UI today)"]
    end

    subgraph backend["backend/ (support_agent)"]
        cli["support-agent-ask<br/>ask_cli.py"]
        agentgraph["Routed agent graph<br/>routed_agent.py"]
        tools["Tools<br/>store_tools.py · tools.py"]
        client["StoreClient<br/>store_client.py (httpx2)"]
        api["support-api :8002<br/>FastAPI"]
        worker["support-worker<br/>(startup check only)"]
    end

    subgraph store["store_api/ (someone else's system)"]
        sapi["store-api :8001<br/>FastAPI, bearer token"]
    end

    openai(["OpenAI<br/>Responses API"])

    subgraph pg["Postgres 17 + pgvector (Docker)"]
        supportdb[("support DB<br/>tenants, users, conversations,<br/>messages … (tenant-scoped)")]
        storedb[("store DB<br/>customers, orders,<br/>payments, shipments …")]
    end

    redis["Redis"]:::idle
    sqs["ElasticMQ (SQS)"]:::idle

    dev -->|question| cli --> agentgraph
    agentgraph <-->|triage, manager, worker,<br/>merge, supervisor calls| openai
    agentgraph --> tools --> client
    client -->|"GET /orders/{n}<br/>/shipments · /payments"| sapi --> storedb

    staff -->|"POST /auth/login<br/>GET /conversations"| api --> supportdb
    worker -.->|"reads jobs (5.1)"| sqs
    api -.->|"enqueues messages (5.1)"| sqs
    api -.->|"live updates (5.3)"| redis

    classDef idle fill:#eee,stroke:#999,color:#777
```

## 2. One customer message through the agents

What happens for `uv run support-agent-ask "Refund ORD-10007 and change the address on ORD-10005"` (the default `--engine triage`).

```mermaid
flowchart TD
    q["Customer message"] --> triage["<b>triage</b> (gpt-5-mini)<br/>structured output: Triage form<br/>1–3 requests, each with a category and part"]
    triage --> plan["<b>plan()</b><br/>group parts by department<br/>escalate on failure, confidence &lt; 0.7<br/>or no department"]
    plan -->|escalate| esc["<b>escalation</b><br/>hand-over reply"]
    plan -->|"Send(orders, parts)"| orders["<b>Orders department</b><br/>subgraph, see §3"]
    plan -->|"Send(billing, parts)"| billing["<b>Billing department</b><br/>subgraph, see §3"]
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
    ans --> out["Printed trace (round by round) + answer in the terminal"]
```

The two `Send` branches run **at the same time**. `merge` runs once per round, after every branch sent in that round has finished. A hand-over reply that a department wrote itself skips the supervisor (no model wrote it) and goes straight to the result.

## 3. Inside a department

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

## 4. A tool call down to the store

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

## 5. A staff request to support-api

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

## 6. Where it is heading

The target flow from the planning diagram. Built parts are solid; dashed parts show the step that adds them.

```mermaid
flowchart LR
    cust["Customer<br/>chat widget (7.1)"] -.->|message| api["support-api"]
    api -.->|"enqueue (5.1)"| sqs["SQS"]
    sqs -.->|"job (5.1)"| wk["support-worker"]
    wk -.->|"runs"| agents["Agent graph<br/>triage → departments → merge"]
    agents -->|draft| sup["supervisor<br/>accuracy, tone, policy"]
    sup -->|"retry ≤ 2"| agents
    sup -.->|"policy check (6.1)"| pol["policy engine"]
    pol -.->|"risky action (6.2)"| human["human approval<br/>dashboard (7.3)"]
    agents -->|tools| store["store-api"]
    wk -.->|"checkpoints (5.2)"| pg[("Postgres")]
    wk -.->|"events (5.3)"| redis["Redis pub/sub"]
    redis -.->|"SSE (5.3)"| dash["Dashboard / widget"]
```

---

## Change log

| Step | What changed in the flow |
|---|---|
| 4.3 | Doc created. Triage now splits a message into parts; `Send` fans out to Orders and Billing in parallel; `merge` joins the replies. |
| 4.4 | `merge` now writes a draft that the `supervisor` checks against the tool results. Approve ends the run; a retry sends the departments at fault (or only the merge) round again with feedback, at most twice; otherwise a hand-over. §6's supervisor arrows are now built. |
