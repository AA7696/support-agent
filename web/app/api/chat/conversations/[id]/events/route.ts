import { notFound, passThrough, upstreamHeaders } from "@/lib/sse";
import { asCustomer, isUuid, notLoggedIn } from "@/lib/support";

// GET /api/chat/conversations/{id}/events: the customer's live updates (SSE), passed
// through from support-api byte for byte. The browser's EventSource connects here (same
// site, the login cookie goes along); this server adds the customer token, which
// EventSource couldn't send itself, and the Last-Event-ID the browser sends on a reconnect.
export async function GET(
  request: Request,
  ctx: RouteContext<"/api/chat/conversations/[id]/events">,
) {
  const { id } = await ctx.params;
  if (!isUuid(id)) return notFound();
  // request.signal: when the browser goes away, the connection to support-api closes too.
  const upstream = await asCustomer(`/conversations/${id}/events`, {
    headers: upstreamHeaders(request),
    signal: request.signal,
  });
  return upstream ? passThrough(upstream) : notLoggedIn();
}
