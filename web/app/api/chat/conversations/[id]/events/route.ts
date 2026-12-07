import { asCustomer, isUuid, notLoggedIn, passBack } from "@/lib/support";

// GET /api/chat/conversations/{id}/events: the customer's live updates (SSE), passed
// through from support-api byte for byte. The browser's EventSource connects here (same
// site, the login cookie goes along); this server adds the customer token, which
// EventSource couldn't send itself, and the Last-Event-ID the browser sends on a reconnect.
export async function GET(
  request: Request,
  ctx: RouteContext<"/api/chat/conversations/[id]/events">,
) {
  const { id } = await ctx.params;
  if (!isUuid(id)) {
    return Response.json({ error: { code: "not_found", message: "No such conversation" } }, { status: 404 });
  }
  const headers: Record<string, string> = { Accept: "text/event-stream" };
  const lastEventId = request.headers.get("Last-Event-ID");
  if (lastEventId) headers["Last-Event-ID"] = lastEventId;

  // request.signal: when the browser goes away, the connection to support-api closes too.
  const upstream = await asCustomer(`/conversations/${id}/events`, { headers, signal: request.signal });
  if (!upstream) return notLoggedIn();
  if (!upstream.ok || !upstream.body) return passBack(upstream);

  return new Response(upstream.body, {
    headers: {
      "Content-Type": "text/event-stream",
      "Cache-Control": "no-cache, no-transform",
      "X-Accel-Buffering": "no", // tell proxies not to hold events back
    },
  });
}
