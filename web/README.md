# web

The Next.js frontend (Next.js 16, App Router, Cache Components, Tailwind 4). For now: the
mock store page with the customer chat widget (Step 7.1). The staff dashboard comes in 7.2.

```bash
cp .env.example .env.local   # fill in STORE_API_TOKEN and CUSTOMER_TOKEN_SECRET from the repo's .env
npm install
npm run dev                  # http://localhost:3000/store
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

The browser only ever talks to this site. The server side holds the store token, the
customer-token secret and the session secret, and adds a fresh customer token to each
request it passes on to support-api, including the live event stream (D-041). So the
widget can use a plain `EventSource`, which reconnects by itself and sends
`Last-Event-ID`, and support-api needs no CORS.

The customer's stream shows `run` (status), `progress` (a sentence such as "Checking your
payments…") and `reply`; flags and agent names stay on the staff side.

The current conversation's id is kept in `localStorage` (`support-chat:<email>`), so a
reload shows the history and carries on; a resolved conversation starts a new one.
