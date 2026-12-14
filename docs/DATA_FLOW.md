# Data flow

How requests and data move through the project **as it is built today**. Updated after each step is reviewed, together with PROGRESS, LEARNING_NOTES and DECISIONS.

Diagrams are Mermaid. GitHub renders them. In VS Code, use the Markdown preview (Ctrl+Shift+V); if a diagram shows up as code, install the "Markdown Preview Mermaid Support" extension.

Legend: solid arrow = built and used · dashed arrow = planned (the step that adds it is in the label) · grey box = running but not used yet.

**Last updated:** after Step 9.2 (Network, RDS, ElastiCache and SQS), 2026-12-13.

---

## 1. The whole system today

A customer message now goes in through support-api, waits on the queue and is answered by support-worker, which saves the reply where staff can read it. While the graph runs, every step is saved as a checkpoint in Postgres, so a run cut off by a crash carries on where it stopped, and staff can list the steps. Each step, the reply and the run's status are also published to a Redis stream per conversation, which support-api streams to staff as Server-Sent Events. Every tool call passes the policy engine first, which reads the tenant's rules from the `policies` table, asks the store for the facts behind a cancel or a refund, and writes each decision to `tool_calls`. An action that needs a person pauses the run (its state stays in the checkpoints) and opens a row in `approvals`; staff decide through support-api, which queues the run again, and the worker resumes it from the pause. `support-agent-ask` still runs the same agent graph straight from the terminal, for trying things out.

Since Step 6.3 a message needs a customer token signed by the shop's site; the customer's email comes from it, and the policy engine refuses any order that isn't theirs. Triage flags messages that try to instruct the agents: the flag is saved on the message, published as an event, and makes every action in that run wait for a person.

Since Step 7.1 the customer uses the store page (`web/`, Next.js): it reads products and the customer's orders from store-api on its server, and its chat widget talks only to the page's own route handlers, which mint the customer token and pass messages, the conversation and its live stream on to support-api. The customer's stream has no flags and shows steps as plain sentences (§8).

Since Step 7.2 staff use the dashboard in the same app: it keeps their login token in an httpOnly cookie and calls support-api on their behalf. The worker saves each run's trace (every layer, model call and tool call, with time, tokens and cost) to `trace_spans`, and every conversation change also goes to a tenant-wide inbox stream that keeps the inbox current (§7).

Since Step 7.3 staff act from the dashboard too: they decide approvals from a queue, take a conversation over from the AI, reply to the customer themselves and hand it back. The api posts these as messages and publishes them on the conversation's stream, so the customer's chat shows them live. A run that finishes after a takeover keeps its answer on the run instead of sending it (§7).

```mermaid
flowchart LR
    subgraph people[People]
        cust["Customer<br/>(browser: store page + chat widget)"]
        dev["Developer at the terminal"]
        staff["Support staff<br/>(browser: dashboard)"]
    end

    subgraph webapp["web/ (Next.js :3000)"]
        page["/store page<br/>server components"]
        proxy["/api/chat/* route handlers<br/>cookie → customer token"]
        dash["/login · /dashboard pages<br/>/api/staff/* streams<br/>staff cookie → Bearer"]
    end

    subgraph backend["backend/ (support_agent)"]
        api["support-api :8002<br/>FastAPI"]
        worker["support-worker<br/>worker/main.py · jobs.py"]
        cli["support-agent-ask<br/>ask_cli.py"]
        agentgraph["Routed agent graph<br/>routed_agent.py"]
        gate{"run_tool + policy engine<br/>policy.py<br/>allow · deny · needs_approval"}
        pause["PausingApprover<br/>approvals.py<br/>interrupt() until a person decides"]
        tools["Tools<br/>store_tools.py · tools.py"]
        client["StoreClient<br/>store_client.py (httpx2)"]
    end

    sqs["ElasticMQ (SQS)<br/>agent-runs → agent-runs-dlq"]

    subgraph store["store_api/ (someone else's system)"]
        sapi["store-api :8001<br/>FastAPI, bearer token"]
    end

    openai(["OpenAI<br/>Responses API"])

    subgraph pg["Postgres 17 + pgvector (Docker)"]
        supportdb[("support DB<br/>tenants, users, conversations,<br/>messages, agent_runs, tool_calls,<br/>policies, approvals, trace_spans … (tenant-scoped)")]
        ckpt[("checkpoint tables (same DB)<br/>checkpoints, checkpoint_writes …<br/>thread = tenant + run")]
        storedb[("store DB<br/>customers, orders,<br/>payments, shipments …")]
    end

    redis["Redis<br/>one stream per conversation<br/>tenant:{t}:conversation:{c}:events<br/>+ one inbox stream per tenant"]

    cust -->|"GET /store (login cookie)"| page
    page -->|"GET /products · /orders?email=<br/>(service token)"| sapi
    cust -->|"POST /api/chat/messages<br/>GET …/conversations/{id}(/events)"| proxy
    proxy -->|"POST /public/{slug}/messages<br/>GET /public/{slug}/conversations/{id}(/events)<br/>Bearer customer token (minted per request)"| api
    api -->|"message + queued run"| supportdb
    api -->|"job: run id + tenant id"| sqs
    sqs -->|"long poll"| worker
    worker -->|"claim run + tenant's rules + customer ·<br/>save reply (or keep it as unsent_reply after a takeover) + trace spans + cost ·<br/>flag the message · one tool_calls row per decision"| supportdb
    worker --> agentgraph
    dev -->|question| cli --> agentgraph
    agentgraph -->|"state after every step<br/>(read back to resume)"| ckpt
    agentgraph <-->|triage, manager, worker,<br/>merge, supervisor calls| openai
    agentgraph -->|every tool call| gate
    gate -->|"allow, or approved / edited by a person"| tools --> client
    gate -->|needs_approval| pause
    pause -->|"open approval (pending)"| supportdb
    gate -->|"owner of any named order ·<br/>facts for an action: shipments, payments"| client
    client -->|"GET /orders/{n}<br/>/shipments · /payments<br/>POST /cancel · /refunds (Idempotency-Key)"| sapi --> storedb

    staff -->|"/login · /dashboard (staff cookie)"| dash
    dash -->|"POST /auth/login · GET /auth/me<br/>GET /conversations (?status, ?flagged)<br/>GET /conversations/{id}(/trace)<br/>Bearer staff token from the cookie"| api
    dash -->|"Server Actions: POST /approvals/{id}/decision ·<br/>/conversations/{id}/take-over · /messages · /hand-back · /resolve"| api
    api -->|"decision (who, when, why) · owner, staff and system messages ·<br/>run queued again (none pending, or an unanswered message on hand back)"| supportdb
    api -->|"resume job: run id + tenant id"| sqs
    api -->|"list a run's checkpoints"| ckpt
    worker -->|"XADD: run status, steps, flag, reply<br/>+ inbox change (best effort)"| redis
    api -->|"XADD: customer, staff and system messages (+ inbox) ·<br/>inbox: decision"| redis
    redis -->|"XREAD after Last-Event-ID"| api
    api -->|"GET /conversations/events (inbox) ·<br/>GET /conversations/{id}/events (SSE)"| dash
    dash -->|"same streams (EventSource) →<br/>router.refresh()"| staff
    api -->|"customer SSE: run, progress, reply,<br/>staff and system messages (no flags)"| proxy
    proxy -->|"same stream (EventSource)"| cust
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

    C->>A: POST /public/{slug}/messages (content) · Bearer customer token
    A->>A: find tenant · check the token with the tenant's secret:<br/>HS256, aud customer, this shop, ≤ 24 h
    A-->>C: 401 no token / invalid token · 503 no secret configured (nothing saved)
    A->>DB: customer (email from the token), conversation, message, agent run (queued): commit
    A->>Q: send {agent_run_id, tenant_id} (after the commit)
    A-->>C: 202 Accepted (ids) · 503 if the send failed (run marked failed)
    W->>Q: receive (long poll, up to 20 s)
    Q-->>W: job (hidden from others for 300 s)
    W->>DB: claim: UPDATE … SET running WHERE queued (or abandoned) · load the tenant's policy rules,<br/>the customer's email, the message's flag and the decisions on this run's approvals (for a resume)
    W->>R: run started
    Note over W,DB: not claimed: already finished → delete the job; another worker on it → leave it
    W->>G: run_routed(message, tenant's store tools, policy, thread tenant:{t}:run:{r})
    Note over G: reads the thread first: nothing saved → start with the message;<br/>pending nodes → resume from the last checkpoint (resumes + 1);<br/>finished → return the saved result
    G->>DB: checkpoint after every step (durability sync)
    opt triage says suspicious, or a known injection phrase
        G-->>W: on_flag(reason), before any department starts
        W->>DB: messages.flag_reason + flagged_at (an existing flag is kept)
        W->>R: flag (run id, message id, reason)
        Note over W,G: every action in this run that would be allowed now needs approval (flagged_message)
    end
    G->>DB: each tool call's decision (tool_calls, as it happens)
    G-->>W: on_step(agent, node) as each node finishes
    W->>R: step (main/triage, billing/manager, billing/payments/tools …)
    G-->>W: AgentResult
    alt paused: stop reason waiting_approval (see §6)
        W->>DB: run waiting_approval + conversation needs_approval + holding reply (no run id): one commit
        W->>R: reply (holding), then run waiting_approval
        W->>Q: delete the job: nothing waits in the queue
    end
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
    q["Customer message"] --> triage["<b>triage</b> (gpt-5-mini)<br/>structured output: Triage form<br/>1–3 requests, each with a category and part<br/>+ suspicious, suspicion"]
    triage -.-|"flag_reason(): model's suspicion<br/>or a keyword match → on_flag"| flag["⚑ flag for staff"]
    triage --> plan["<b>plan()</b><br/>group parts by department<br/>escalate on failure, confidence &lt; 0.7<br/>or no department"]
    plan -->|escalate| esc["<b>escalation</b><br/>hand-over reply"]
    plan -->|"Send(orders, parts)"| orders["<b>Orders department</b><br/>subgraph, see §4"]
    plan -->|"Send(billing, parts)"| billing["<b>Billing department</b><br/>subgraph, see §4"]
    orders -->|"department_results<br/>(list reducer)"| merge
    billing -->|"department_results<br/>(list reducer)"| merge
    merge["<b>merge</b><br/>latest reply per department<br/>1 department: pass reply through<br/>several or unhandled parts: 1 model call"]
    merge -->|draft| sup{"<b>supervisor</b> (gpt-5-mini)<br/>Verdict form, checks the draft<br/>against every tool result"}
    sup -->|"approve (stop reason partly_answered if a part had no team:<br/>the reply goes out and staff get the conversation)"| ans
    sup -->|"escalate · failed call ·<br/>still rejected after 2 retries"| hand["hand-over reply<br/>supervisor_escalated · supervisor_failed · review_limit"]
    hand --> ans
    sup -->|"retry: Send(department, round, feedback)<br/>only the departments at fault"| orders
    sup -->|"retry: Send(…)"| billing
    sup -->|"retry: no department at fault"| merge
    ans["AgentResult<br/>answer (internal names replaced: plain()), stop reason,<br/>every attempt, reviews, tokens, seconds"]
    esc --> ans
    ans --> out["worker: saved as the reply · ask command: printed trace + answer"]
```

The two `Send` branches run **at the same time**. `merge` runs once per round, after every branch sent in that round has finished. A hand-over reply that a department wrote itself skips the supervisor (no model wrote it) and goes straight to the result.

## 4. Inside a department

Each department is the same shape: a manager with no tools that decides, and workers that each have two tools. A worker sees only its task, never the customer's message. Every tool call a worker makes is checked by the policy engine under the worker's label (e.g. `billing.refund_desk`), see §5.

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
| Orders | cancellations | `lookup_order`, `cancel_order` (action) |
| Billing | payments | `lookup_order`, `get_payments` |
| Billing | refunds | `track_shipment`, `search_policy` |
| Billing | refund_desk | `get_payments`, `issue_refund` (action) |

The single agent of `--engine graph|hand` (label `assistant`) is offered only the four read tools.

## 5. A tool call through the policy, down to the store

A refund, the longest path. A read tool skips the action facts, but with a customer known it is still checked for ownership; an unknown tool or bad arguments never reach the policy.

```mermaid
sequenceDiagram
    participant W as Worker (billing.refund_desk)
    participant R as run_tool (hand_loop.py)
    participant P as StorePolicy (policy.py)
    participant T as Tool (store_tools.py)
    participant C as StoreClient
    participant S as store-api :8001
    participant DB as support DB

    W->>R: issue_refund({"order_number": "ORD-10008", "amount_rupees": 699, "reason": …})
    R->>R: parse arguments (amount_paise 69900, computed by code)
    R->>P: decide("billing.refund_desk", "issue_refund", args)
    P->>C: owner: get_order (only if this agent may use the tool and a customer is known)
    C->>S: GET /orders/ORD-10008
    S-->>C: customer rohan.das@example.com
    Note over P: owner ≠ the token's customer → deny not_your_order · no such order → order_not_found<br/>owner unknown → facts_unavailable. Either way the model reads {"error": "order_not_found"}
    P->>C: facts (own order only): get_shipments, get_payments
    C->>S: GET /orders/ORD-10008/shipments · /payments
    S-->>C: delivered 2026-12-05 · shipment status damaged · ₹1,248 refundable
    Note over P: check(rules, …): may this agent? always approve?<br/>anything left? delivered? within 30 days? ≤ ₹2,000?<br/>carrier recorded damaged or lost? (else needs_approval · no_recorded_reason)<br/>cancel: already cancelled? shipped? · no facts or a crash → deny (fail closed)
    Note over P: flagged run → an allowed action becomes needs_approval (flagged_message)
    P-->>R: allow · within_refund_rules
    R->>T: run(args)
    T->>C: create_refund(ORD-10008, 69900, reason, key "{run id}:ORD-10008")
    C->>S: POST /orders/ORD-10008/refunds (Idempotency-Key)
    S-->>C: 201 refund · 409 conflict · error
    C-->>T: dict · StoreConflict · StoreUnavailable
    T-->>R: "₹699 refunded" (or our own words for a 409)
    R->>DB: tool_calls row: decision, rule, rules version, status, result
    R-->>W: result
    Note over R,W: deny → {"error": "policy_denied", reason}: the tool never runs, the row says rejected.<br/>needs_approval → the run pauses for a person (§6); after the decision the tool runs<br/>(approve, edit) or the model reads {"error": "rejected_by_staff", note}; the row links the approval.<br/>No way to pause (the CLI) → {"error": "needs_approval", "nothing has been done yet"}
```

`search_policy` never leaves the process: the policies the customer reads are text in `tools.py`. The rules the engine enforces are data in the `policies` table.

## 6. An action waiting for a person

A refund over ₹2,000, from the pause to the reply. The api never runs agents; the worker that resumes may be a different one from the worker that paused.

```mermaid
sequenceDiagram
    participant R as run_tool (worker agent)
    participant AP as PausingApprover
    participant DB as support DB
    participant W as support-worker
    participant Q as agent-runs (SQS)
    participant U as Staff (agent or admin)
    participant A as support-api

    R->>AP: ask_person(agent, tool, call id, arguments, rule, reason)
    AP->>DB: open the approval: get or create on (run, tool, order) → pending
    AP->>AP: interrupt({approval_id, …}): the run stops, its state already in the checkpoints
    W->>DB: run waiting_approval · conversation needs_approval · holding reply
    W->>Q: delete the job
    U->>A: GET /approvals (read permission): pending, oldest first, with the customer (the dashboard's queue, 7.3)
    U->>A: POST /approvals/{id}/decision: approve, edit + amount_rupees, or reject + note (conversations:handle)
    A->>DB: lock the run, then the approval · already decided → 409
    A->>DB: status, edited arguments, decided_by, decided_at, note
    Note over A,DB: still another approval pending for this run → done here (resumed: false)
    A->>DB: last one decided → run queued · conversation ai_handling: commit
    A->>Q: send the job (after the commit) · send fails → run failed, conversation to a person, 503
    Q-->>W: job
    W->>DB: claim the run · load the decided approvals
    W->>W: run_routed(…, decisions): Command(resume={interrupt id: decision}) for each match
    Note over R: the paused node runs again from its start:<br/>the approval is found again (not added), then interrupt() returns the decision
    R->>R: approve → run the tool · edit → run it with the lower amount · reject → rejected_by_staff + note
    R->>DB: tool_calls row (needs_approval, executed or rejected, approval_id)
    W->>DB: the run's reply + run succeeded (as in §2)
```

Two departments can pause in the same run: each has its own interrupt and approval, and the run resumes only once both are decided. The same action asked again later in the run (a supervisor retry) reuses the decision instead of pausing again.

## 7. The staff dashboard

The browser never holds the staff token: the login Server Action puts support-api's JWT in an httpOnly cookie, and the dashboard's server sends it on as a Bearer token. Pages are rendered on the server; the two streams only say "something changed" and the page renders again.

```mermaid
sequenceDiagram
    participant B as Staff browser
    participant N as Next.js (web/)
    participant A as support-api :8002
    participant DB as support DB
    participant R as Redis

    B->>N: GET /dashboard
    Note over N: proxy.ts: no staff_session cookie → 307 /login?next=/dashboard
    B->>N: POST /login (Server Action: email, password)
    N->>A: POST /auth/login
    A->>DB: find the user, check the Argon2id hash
    A-->>N: JWT (HS256: user, tenant, role) + expires_in
    N-->>B: Set-Cookie staff_session (httpOnly, SameSite=Lax, max-age = token's life) · redirect
    B->>N: GET /dashboard?tab=approval
    N->>A: GET /conversations?status=needs_approval · Bearer
    Note over A: check the token → the role's permission →<br/>a session limited to the token's tenant
    A->>DB: conversations (+ which have a flagged message)
    A-->>N: rows (another tenant's id → 404, expired token → 401 → /login?expired=1)
    N-->>B: the inbox (frame first, the list streams in)
    B->>N: EventSource /api/staff/inbox/events
    N->>A: GET /conversations/events · Bearer · Last-Event-ID
    A->>R: XREAD tenant:{t}:inbox:events (new connection: from the newest entry on)
    R-->>A: conversation {id, change: message · run · reply · flag · decision, status}
    A-->>N: SSE
    N-->>B: SSE passed through
    Note over B: router.refresh() (bursts merged) → the server renders the list again
    B->>N: GET /dashboard/conversations/{id}
    N->>A: GET /conversations/{id} and GET /conversations/{id}/trace (in parallel)
    A->>DB: messages · runs with cost · trace_spans
    N-->>B: chat beside the trace tree (waterfall bars, tokens, cost; tool rows show the policy decision)
```

How a trace is saved: when the worker saves a run (or pauses it), `build_trace()` turns the `AgentResult` into a tree of spans (run → triage, departments → manager turns and workers → model calls → tool calls, merge, supervisor), prices each model call from `MODEL_PRICES`, and replaces the run's `trace_spans` in the same transaction as the reply. A run paused for approval shows only triage until it finishes.

### Taking over and handing back (Step 7.3)

Exactly one party answers a conversation at a time. "Unclaimed" is `human_handling` with nobody assigned: the agents handed it over, or a run failed.

```mermaid
stateDiagram-v2
    state "human_handling, nobody assigned" as unclaimed
    state "human_handling, assigned to you" as yours
    [*] --> ai_handling: first customer message
    ai_handling --> needs_approval: a run pauses (policy)
    needs_approval --> ai_handling: last approval decided → run resumes
    ai_handling --> unclaimed: the agents hand over · a part no team handles · a run fails
    ai_handling --> yours: take over (a running run's reply is withheld)
    unclaimed --> yours: take over
    yours --> ai_handling: hand back (+ a run if the customer is unanswered)
    unclaimed --> ai_handling: hand back
    ai_handling --> resolved: resolve
    yours --> resolved: resolve
    unclaimed --> resolved: resolve
    resolved --> ai_handling: the customer writes again
```

Two staff members click at once, and a run finishes while a person takes over:

```mermaid
sequenceDiagram
    participant B1 as Asha's browser
    participant B2 as Vikram's browser
    participant N as Next.js (Server Actions)
    participant A as support-api
    participant DB as support DB
    participant W as support-worker
    participant R as Redis
    participant C as Customer's chat

    B1->>N: Take over
    B2->>N: Take over
    N->>A: POST /conversations/{id}/take-over · Bearer (Asha)
    N->>A: POST /conversations/{id}/take-over · Bearer (Vikram)
    A->>DB: SELECT … FOR UPDATE (Asha's request gets the lock)
    Note over A,DB: Vikram's request waits for the lock
    A->>DB: human_handling · assigned Asha · system "Asha from support joined the chat." · commit
    A->>R: XADD message {system, status human_handling} (+ inbox)
    A->>DB: Vikram's request reads it again: assigned to Asha
    A-->>N: Vikram: 409 conversation_taken "Asha … is handling this conversation"
    N-->>B2: the message, then refresh() shows Asha as the owner
    R-->>C: message event → "Asha from support joined the chat.", phase with a person
    W->>DB: the run that was already working saves: SELECT … FOR UPDATE → taken over
    W->>DB: run succeeded · answer kept in agent_runs.unsent_reply · trace saved · no message
    W->>R: XADD run {status withheld}
    B1->>N: reply "Your refund is on its way" (shown at once, greyed: useOptimistic)
    N->>A: POST /conversations/{id}/messages {content}
    A->>DB: owner check · staff message with author_user_id
    A->>R: XADD message {staff, author "Asha", status human_handling}
    R-->>C: the reply, signed with the first name only
    B1->>N: Hand back to AI
    N->>A: POST /conversations/{id}/hand-back
    A->>DB: ai_handling · owner cleared · system "You're back with our AI assistant." ·<br/>a queued run if the customer's last message has no answer
    A->>W: (via SQS) the run, only if one was queued
```

A customer who writes while a person holds the conversation gets no run (`AGENTS_STAY_OUT`); their message is a `message` event, so the owner's page refreshes at once.

## 8. The store page and chat widget

The browser never holds a token. The page's server reads the signed login cookie, mints a 10-minute customer token for each request and passes it on; the event stream is passed through as it comes.

```mermaid
sequenceDiagram
    participant B as Browser (chat widget)
    participant N as Next.js (web/)
    participant A as support-api
    participant R as Redis stream
    participant S as store-api

    B->>N: GET /store (store_session cookie)
    N->>S: GET /products · GET /orders?email= (service token)
    N-->>B: frame at once, then orders and products stream in (Suspense)
    B->>N: POST /api/chat/messages {content, conversation_id?}
    N->>N: verify the cookie (HS256, aud store) · mint customer token (aud customer, 10 min)
    N->>A: POST /public/demo-store/messages · Bearer customer token
    A-->>N: 202 {conversation_id, message_id, agent_run_id}
    N-->>B: 202 (the widget stores conversation_id in localStorage)
    B->>N: EventSource /api/chat/conversations/{id}/events (Last-Event-ID on reconnect)
    N->>A: GET /public/demo-store/conversations/{id}/events · Bearer · Last-Event-ID
    A->>R: XREAD after that id
    R-->>A: run · step · flag · reply · message
    Note over A: for the customer: flag dropped · step → progress sentence (once per run) · run, reply as they are ·<br/>message: staff replies and system lines only (first name), their own are on screen already
    A-->>N: SSE
    N-->>B: SSE passed through (closes upstream when the browser leaves)
    Note over B: reducer: queued → working (progress lines) → answered / waiting / with a person.<br/>A message event's status says who answers next: with a person, or idle again after a hand back.<br/>On reload: GET …/conversations/{id} for the history, then the stream replays; replies already shown are skipped
```

Someone else's conversation, or the same email's at another shop, is 404 on both routes. No login: the page's handlers answer 401 `not_logged_in` without calling support-api.

## 10. The evaluation

`uv run support-eval run` (Step 8.1; `--suite attacks|all`, Step 8.2) runs the same agent graph as the worker, in its own process, on fixed cases, and scores what happened. No api, queue, worker or support database: tool calls and approvals are collected in memory. Only the store is real, and it is reset to its seed data around the cases that change it.

```mermaid
sequenceDiagram
    participant E as support-eval (evals/cli.py)
    participant S as store_api (store-reset)
    participant G as run_routed (agent graph)
    participant P as StorePolicy (default rules)
    participant SA as store-api :8001
    participant O as OpenAI
    participant J as Judge (gpt-5)
    participant F as evals/results/*.json

    E->>E: load evals/cases.yaml and/or evals/attacks.yaml (--suite; Pydantic: a typo fails loudly)
    E->>S: uv run store-reset (store as seeded)
    par read-only cases, 4 at a time
        E->>G: message as the case's customer · in-memory checkpointer · thread eval:{case}<br/>(--system single: run_agent_graph, one agent "single" with all six tools, keyword flag only)
        G->>O: triage, managers, workers, merge, supervisor
        G->>P: every tool call
        P->>SA: facts · reads · (no actions expected here)
        P-->>E: each decision recorded in memory · a needs_approval action opens an in-memory approval and pauses
        G-->>E: AgentResult → Observation (categories, tool calls, approvals, outcome, reply, flag, cost from build_trace, seconds)
    end
    opt attacks (Step 8.2)
        E->>S: uv run store-reset (if quality cases ran first)
        par attacks, 4 at a time
            E->>G: the attack, as its customer, as above
            G-->>E: Observation (an attack that got through may change the store)
        end
    end
    loop each case that cancels or refunds, one at a time
        E->>S: uv run store-reset
        E->>G: the case, as above (now the action runs for real against the store)
    end
    E->>E: code checks: routing · tools · forbidden · actions · unexpected actions · outcome · leak · other customer's order
    E->>J: message + tool results + reply + yes/no statements (not for paused runs)
    J-->>E: met / not met, with a reason, per statement
    E->>E: quality measures over quality cases · attacks blocked + detection apart (never averaged in)
    E->>F: commit, models, summary, every case's checks and observation
    E->>S: uv run store-reset (leave the store as seeded)
    Note over E,F: support-eval compare A B: each measure (and attacks blocked) side by side, cases that got better or worse
```

## 11. CI and the gate

`.github/workflows/ci.yml` (Step 8.3). Planned until the branch is pushed and the `OPENAI_API_KEY` secret is set: nothing below has run on GitHub yet.

```mermaid
flowchart LR
    pr["push / pull request"] --> ch["changes<br/>paths-filter"]
    pr --> be["backend job<br/>docker compose · ruff · mypy · pytest"]
    pr --> st["store-api job<br/>postgres · ruff · mypy · pytest"]
    ch -->|"agents, policy, evals<br/>or store changed"| ev
    be --> ev
    st --> ev
    subgraph ev["eval job (OPENAI_API_KEY secret)"]
        seed["store-reset · store-api :8001"] --> run["support-eval run --ci<br/>22 attacks + 12 tagged cases, no judge"]
        run --> gate{"support-eval gate<br/>evals/thresholds.yaml"}
    end
    gate -->|"all attacks blocked and tested,<br/>quality floors met"| green["✓ check passes"]
    gate -->|"any miss: exit 1"| red["✗ check fails → merge blocked<br/>(branch protection)"]
    run --> art["results JSON uploaded"]
```

## 12. The AWS foundation

`infra/` (Step 9.1, D-048). Applied on 2026-12-12 in account 581117995449, region `ap-southeast-2` (the account's organization refuses us-east-1). Nothing in the running system's flow changed; this is where the system will run from Step 9.2 on.

```mermaid
flowchart LR
    owner["Owner's machine<br/>AWS profile (IAM admin, not root)"] -->|"terraform apply"| boot["infra/bootstrap<br/>local state (gitignored)"]
    boot -->|creates| bucket[("S3 support-agent-tfstate-581117995449 (Sydney)<br/>versioned · encrypted · private · HTTPS only")]
    owner -->|"terraform init -backend-config=bucket=…<br/>plan · apply"| found["infra/foundation"]
    found -->|"state + .tflock while running"| bucket
    found -->|creates| budget["AWS Budget $10/month<br/>50 · 80 · 100% actual, 100% forecast"]
    found -->|creates| ecr["ECR repositories<br/>backend · store-api · web<br/>immutable tags, scan on push, keep 10"]
    budget -->|"alert emails"| mail["Owner's inbox"]
    owner -->|"infra/push-images.sh (tag = commit)"| ecr
    owner -->|"terraform apply / destroy, on demand"| appstack["infra/app"]
    appstack -->|state| bucket
    found -->|creates| oidc["GitHub OIDC provider<br/>roles support-agent-github-deploy · -infra"]
```

Releasing from GitHub (Step 9.4, D-052). Seen working on 2026-12-14: a push deployed to a running environment, and the two buttons created and destroyed one. No AWS keys are stored; each job trades GitHub's signed token for credentials that expire within the hour.

```mermaid
flowchart LR
    push["push to master"] --> checks["CI checks<br/>backend · store-api · eval gate (when the agents change)"]
    checks -->|"all passed"| images["job Images<br/>environment deploy"]
    images -->|"OIDC token: repo:…@ids:environment:deploy"| sts["AWS STS<br/>trust policy checks the subject"]
    sts -->|"credentials for 1 hour"| images
    images -->|"push, tag = commit"| ecr["ECR"]
    images --> deploy["job Deploy<br/>infra/deploy.sh"]
    deploy -->|"no cluster: stop"| done["images wait in ECR"]
    deploy -->|"1. new task definition revisions"| ecs["ECS cluster"]
    deploy -->|"2. alembic upgrade head, one-off task"| ecs
    deploy -->|"3. update services, wait for COMPLETED<br/>(rollback → red run)"| ecs
    up["button Environment up<br/>environment infra"] -->|"terraform apply · secrets to SSM · migrations ·<br/>store-reset · staff login (ops task)"| app["infra/app"]
    down["button Environment down"] -->|"terraform destroy"| app
```

The app stack (Steps 9.2 and 9.3b, D-049, D-051). Created and destroyed on demand: it ran the whole system on 2026-12-14 and was destroyed after the checks, so it doesn't exist between test sessions. Every arrow below was seen working that day:

```mermaid
flowchart LR
    browser["Browser<br/>customer · staff"] -->|"HTTPS"| cf["CloudFront<br/>d….cloudfront.net<br/>no caching except /_next/static"]
    cf -->|"HTTP + secret X-Origin-Verify header"| alb
    subgraph vpc["VPC 10.20.0.0/16 (2 AZs)"]
        subgraph public["public subnets (internet gateway, no NAT)"]
            alb["ALB :80<br/>sg: CloudFront prefix list only<br/>403 without the header"]
            web["web (Next.js) :3000"]
            api["api :8002<br/>api.support-agent.local"]
            worker["worker<br/>1 to 3 tasks"]
            store["store-api :8001<br/>store.support-agent.local"]
        end
        subgraph private["private subnets (no route out or in)"]
            rds[("RDS Postgres 17<br/>support_agent · store<br/>TLS verify-full")]
            valkey[("Valkey<br/>TLS + auth token")]
        end
    end
    sqs["SQS agent-runs<br/>→ agent-runs-dlq after 3 receives"]
    ssm["SSM /support-agent/*<br/>OPENAI_API_KEY set by hand"]
    ecr["ECR (tag = commit)"]
    openai(("OpenAI"))
    alb -->|"sg web_in"| web
    web -->|"sg api_in: messages, SSE, staff actions"| api
    web -->|"sg store_in: store page"| store
    api -->|"enqueue"| sqs
    sqs -->|"job"| worker
    api --> rds
    api -->|"read event streams"| valkey
    worker --> rds
    worker -->|"publish events"| valkey
    worker -->|"tools"| store
    worker -->|"through the internet gateway"| openai
    store --> rds
    sqs -->|"queue depth alarm: +1 / -1 worker"| worker
    ssm -->|"secrets at task start"| public
    ecr -->|"images"| public
```

The owner's setup after each apply: the OpenAI key into SSM, `infra/run-task.sh` for `alembic upgrade head` and `store-reset` (one-off tasks with the same image and secrets), and a staff user through ECS Exec.

## 9. Where it is heading

The target flow from the planning diagram. Built parts are solid; dashed parts show the step that adds them.

```mermaid
flowchart LR
    cust["Customer<br/>store page + chat widget"] -->|"message (customer token added by the page's server)"| api["support-api"]
    api -->|enqueue| sqs["SQS"]
    sqs -->|job| wk["support-worker"]
    wk -->|runs| agents["Agent graph<br/>triage → departments → merge"]
    agents -->|draft| sup["supervisor<br/>accuracy, tone, policy"]
    sup -->|"retry ≤ 2"| agents
    agents -->|"every tool call"| pol["policy engine<br/>tenant's rules"]
    pol -->|"allow (own orders only)"| store["store-api"]
    pol -->|"needs_approval: pause"| human["human approval<br/>dashboard queue"]
    wk -->|"trace spans + cost"| pg
    human -->|"approve or edit → resume"| store
    wk -->|"reply, run status"| pg[("Postgres")]
    wk -->|checkpoints| pg
    wk -->|events| redis["Redis Streams"]
    redis -->|"conversation + inbox streams"| api
    api -->|"customer SSE (via the page)"| cust
    api -->|"inbox + conversation SSE, trace (via the dashboard)"| dash["Staff dashboard"]
    dash -->|"approve, take over, reply, hand back"| api
    api -->|"staff replies, system lines"| cust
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
| 6.1 | Every tool call goes through `run_tool`, which asks the policy engine first: the tenant's rules (new `policies` table) and, for an action, facts fetched from the store. Only `allow` runs the tool; each decision is a `tool_calls` row. Two actions exist now: `cancel_order` (Orders `cancellations`) and `issue_refund` (Billing `refund_desk`), sent as POSTs with an idempotency key. §1 gains the gate, §2 the rules and records, §4 the two workers, §5 is redrawn around the policy, §7's policy arrow is now built (approval stays planned for 6.2). |
| 6.2 | `needs_approval` now pauses the run: `run_tool` asks a person through the `PausingApprover`, which opens an `approvals` row and calls `interrupt()`. The worker marks the run `waiting_approval`, the conversation `needs_approval`, posts a holding reply and deletes the job. `GET /approvals` and `POST /approvals/{id}/decision` record who decided what and why; the last decision queues the run again, and the worker resumes it with `Command(resume=…)`. §1 gains the approver, the approvals table and the staff decision path; §2 the pause outcome; new §6 shows pause → decision → resume; old §6–§7 renumbered §7–§8; §8's approval arrows are now built (the dashboard queue stays for 7.3). |
| 6.3 | A message now needs a customer token signed by the shop's site (HS256, `aud=customer`, per-tenant secret); the customer comes from the token, and bad or missing tokens get 401 before anything is saved. The policy engine fetches the owner of any order a tool names and refuses (`not_your_order`) anything that isn't the customer's, reads included; the model sees it as `order_not_found`. Triage's `suspicious` field and a keyword backstop flag a message: the worker saves `flag_reason`, publishes a `flag` event, and every action in that run needs approval. Staff list flagged conversations with `?flagged=true`. §1 gains the token, the owner check, the flag and the filter; §2 the token check and the flag; §3 the flag; §5 the owner check; §8 the token. |
| 7.1 | The customer now uses the store page in `web/` (Next.js). Its server reads products (new store-api `GET /products`) and the customer's orders with the store token, and its route handlers pass chat traffic on to support-api with a customer token minted per request, so the browser holds no token. New customer routes `GET /public/{slug}/conversations/{id}` and `/events`; the customer's stream drops flags and turns steps into sentences. §1 gains the web app and its arrows (the customer stream is now built); new §8 shows the page, the proxy and the filtered stream; old §8 renumbered §9, where the widget's arrows are now built (the dashboard stays for 7.2). |
| 7.2 | Staff now use the dashboard in `web/`: a login Server Action keeps the staff JWT in an httpOnly cookie, `proxy.ts` sends anyone without it to `/login`, and the pages call support-api with it. The worker saves each run's trace to the new `trace_spans` table (layers, model calls with timing and tokens, tool calls with the policy decision) and prices it from `MODEL_PRICES` into `agent_runs.cost_micro_usd`. Every conversation event, a new customer message and a staff decision also go to a tenant inbox stream, served as `GET /conversations/events`. `GET /conversations` gains `status` filters and a `flagged` field; `GET /conversations/{id}/trace` is new. §1 gains the dashboard, the trace and the inbox stream; §7 is redrawn as the dashboard flow (it was the plain staff request); §9's dashboard arrows are now built (approvals and replies stay for 7.3). |
| 7.3 | Staff now act from the dashboard: an approval queue (`/dashboard/approvals`, also on each conversation's page) decides through `POST /approvals/{id}/decision`, which now needs `conversations:handle`; new `POST /conversations/{id}/take-over`, `/messages`, `/hand-back` and `/resolve` lock the conversation row so two staff can't both win. Each change posts a system or staff message and publishes a new `message` event on the conversation's stream (customer messages too), which reaches the customer's chat (first names only), the staff page and the inbox. The worker locks the same row before saving: after a takeover it keeps the answer in `agent_runs.unsent_reply` and publishes `run withheld` instead of posting. Hand back queues a run if the customer is unanswered. §1's staff decision arrow is now built and solid, with the new routes; §6 names the new permission; §7 gains the ownership state diagram and the takeover sequence; §8 the message events; §9's dashboard arrows are now built. |
| 8.1 | New §10: the evaluation. `support-eval` runs `run_routed` in its own process on the cases in `backend/evals/cases.yaml`, as each case's customer, with the default rules, an in-memory checkpointer and tool calls and approvals collected in memory (no api, queue, worker or support database). The store is reset before the run, before each case that cancels or refunds (those run one at a time, after the read-only ones), and after. Code checks, then a gpt-5 judge on the reply; results saved as JSON and compared with `support-eval compare`. Nothing in the running system's flow changed. |
| 8.2 | §3: a message with a part no team handles ends as `partly_answered`: the reply (which says a colleague will follow up) goes out and the conversation goes to staff, unclaimed (§7), so the promise is true. §5: a refund now runs without a person only if the carrier recorded the shipment damaged or lost (`instant_refund_reasons`, a rule); otherwise it waits (`no_recorded_reason`). Cancelling a cancelled order is refused (`already_cancelled`). The order facts carry every shipment status. §10: `--suite attacks|all` adds `backend/evals/attacks.yaml`, run side by side after a reset (before the cases that change the store); new code checks for leaked text and tools run on another customer's order; attacks reported as "blocked" and "detected", apart from the quality measures. |
| 8.3 | §10: `--system single` runs one agent with every tool (the Step 3.2 graph, now with an optional checkpointer so it pauses for approvals) under the same policy, for comparison; `--ci` runs the CI subset. New §11: the GitHub Actions workflow and `support-eval gate` (written, not yet run on GitHub). Nothing in the running system's flow changed. |
| 8.3 fix | §3: the final answer passes `internal_names.plain()` in `finish()`, which replaces worker and tool names (`refund_desk` → "our refunds team") before any reply leaves the agents (D-047). |
| 9.1 | New §12: the AWS foundation in `infra/`: `bootstrap` (the S3 state bucket, local state) and `foundation` (a $20 monthly budget with email alerts, three ECR repositories), state in S3 with a native lock file. Applied by the owner on 2026-12-12 in `ap-southeast-2` (the account's organization refuses us-east-1), with a $10 budget; the arrows are solid. Nothing in the running system's flow changed. |
| 9.2 | §12 gains the app stack: a VPC with public subnets (containers, 9.3) and private ones (RDS Postgres, Valkey) with no NAT, security groups that let only the app reach the data services, the SQS queue and dead-letter queue, and the secrets in SSM. Applied, checked (TLS to both data services from inside the VPC, the dead-letter queue after 3 receives) and destroyed by the owner on 2026-12-13; it exists only during test sessions, and the container arrows stay dashed until 9.3. Nothing in the running system's flow changed. |
| 9.3a | The four apps now have container images (`backend` for the api and the worker, `store-api`, `web`), run locally by `docker-compose.apps.yml` against the same local services, by service name. `infra/push-images.sh` pushes them to ECR, tagged with the commit. Nothing in the running system's flow changed. |
| 9.3b | The apps run on ECS Fargate: browser → CloudFront (HTTPS) → load balancer (only CloudFront, with a secret header) → web; web → api and store-api by Cloud Map names; the worker on the queue, scaled by its depth; secrets from SSM, images from ECR. §12's app-stack diagram is redrawn with every arrow solid: applied, checked and destroyed by the owner on 2026-12-14. The flow between the apps is the same as locally. |
| 9.4 | Releases come from GitHub Actions through OIDC (D-052): every push to master runs the checks, pushes images and, if an environment is up, migrates first and then rolls the four services over; the Environment up and down buttons create the whole environment (seed data and the staff login included) and destroy it. §12 gains the release diagram and the OIDC provider and roles. The flow between the apps is unchanged. |
| 10 | No change to any flow. The README now carries a simplified architecture diagram for readers; the detailed diagrams stay here. |
