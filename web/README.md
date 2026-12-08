# web

The Next.js frontend (Next.js 16, App Router, Cache Components, Tailwind 4). The mock store
page with the customer chat widget (Step 7.1) and the staff dashboard (Steps 7.2 and 7.3).

```bash
cp .env.example .env.local   # fill in STORE_API_TOKEN and CUSTOMER_TOKEN_SECRET from the repo's .env
npm install
npm run dev                  # http://localhost:3000/store and http://localhost:3000/dashboard
npm run lint && npx tsc --noEmit
npm run build                # production build (checks the Cache Components rules too)
```

Needs store-api (:8001), support-api (:8002) and support-worker running for orders, products
and replies.

## How it fits together

| Path | What it is |
|---|---|
| `app/store/page.tsx` | The shop (server component): login picker, your orders, products, the chat |
| `app/store/actions.ts` | Log in / log out (Server Actions that set the session cookie) |
| `app/api/chat/...` | Route handlers the widget calls; they pass requests on to support-api |
| `components/chat-widget.tsx` | The chat (client component): sends, then follows the live updates |
| `lib/chat-state.ts` | The widget's state machine: idle → sending → queued → working → answered |
| `lib/session.ts` | The mock login: a signed, httpOnly cookie (no passwords) |
| `lib/customer-token.ts` | Signs a short customer token for support-api (D-040), per request |
| `lib/store.ts` | Products and orders from store-api, with the shop's service token |
| `lib/config.ts` | Settings; `server-only`, so a client component can't import secrets |
| `app/login/` | Staff login: a Server Action keeps support-api's token in an httpOnly cookie |
| `proxy.ts` | Sends visitors without the staff cookie from `/dashboard/*` to `/login` |
| `app/dashboard/page.tsx` | The inbox: tabs by status and flags, refreshed live |
| `app/dashboard/conversations/[id]/` | The chat beside each run's trace |
| `components/trace-view.tsx` | The trace as a tree of `<details>` rows with waterfall bars |
| `components/live-refresh.tsx` | Listens to a stream and re-renders the page on change |
| `app/dashboard/approvals/` | The approval queue, oldest first (Step 7.3) |
| `app/dashboard/actions.ts` | Server Actions: decide, take over, reply, hand back, resolve |
| `components/approval-card.tsx` | One paused action: rule, reason, arguments; approve / edit / reject |
| `components/staff-chat.tsx` | The conversation's controls and chat; staff replies are optimistic |
| `app/api/staff/...` | The staff streams, passed through with the token from the cookie |
| `lib/staff.ts`, `lib/sse.ts` | Calls to support-api as staff; the SSE pass-through |

The browser only ever talks to this site. The server side holds the store token, the
customer-token secret and the session secret, and adds a fresh customer token to each
request it passes on to support-api, including the live event stream (D-041). So the
widget can use a plain `EventSource`, which reconnects by itself and sends
`Last-Event-ID`, and support-api needs no CORS.

The customer's stream shows `run` (status), `progress` (a sentence such as "Checking your
payments…") and `reply`; flags and agent names stay on the staff side.

The current conversation's id is kept in `localStorage` (`support-chat:<email>`), so a
reload shows the history and carries on; a resolved conversation starts a new one.

## The dashboard

Log in at `/login` with a staff account (`uv run support-create-user` in `backend/`). The
token support-api returns stays in an httpOnly cookie for its 60 minutes; when it expires,
the next page load sends you back to `/login`. `proxy.ts` only checks that the cookie
exists; support-api checks the token on every request.

The inbox and the conversation page are rendered on the server. Each listens to its own
stream (the tenant's inbox, or the conversation's) and re-renders when an event arrives,
so the data shown always comes from the api. The trace shows, per run: triage, each
department and worker, every model call (time, tokens, cost) and every tool call with
the policy's decision; click a row for its details.

## Acting on conversations (Step 7.3)

Agents and admins see buttons; viewers don't (support-api refuses them anyway). Approvals
are decided at `/dashboard/approvals` or on the conversation's page. On a conversation:
**Take over** (the AI stops answering; a run already working keeps its answer instead of
sending it), reply in the box, **Hand back to AI** (it answers anything left unanswered),
**Resolve**. If a colleague got there first, you see their name and the page refreshes.

Decisions and takeovers wait for the server; a reply shows at once, greyed, while it is
sent (`useOptimistic`), and goes back into the box if sending fails. The customer's chat
shows staff replies with the first name, and lines such as "Asha from support joined the
chat."

