import { notFound, passThrough, staffLoginRequired, upstreamHeaders } from "@/lib/sse";
import { asStaff } from "@/lib/staff";
import { isUuid } from "@/lib/support";

// GET /api/staff/conversations/{id}/events: one conversation's full stream (steps and
// flags included: this is the staff side), passed through with the staff token (7.2).
export async function GET(
  request: Request,
  ctx: RouteContext<"/api/staff/conversations/[id]/events">,
) {
  const { id } = await ctx.params;
  if (!isUuid(id)) return notFound();
  const upstream = await asStaff(`/conversations/${id}/events`, {
    headers: upstreamHeaders(request),
    signal: request.signal,
  });
  if (!upstream) return staffLoginRequired();
  return passThrough(upstream);
}
