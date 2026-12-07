import { notFound, passThrough, staffLoginRequired, upstreamHeaders } from "@/lib/sse";
import { asStaff } from "@/lib/staff";

// GET /api/staff/inbox/events: the tenant's inbox stream, passed through with the staff
// token from the cookie (Step 7.2). The dashboard's inbox refreshes on each event.
export async function GET(request: Request) {
  const upstream = await asStaff("/conversations/events", {
    headers: upstreamHeaders(request),
    signal: request.signal, // the browser left: close the upstream stream too
  });
  if (!upstream) return staffLoginRequired();
  return upstream.status === 404 ? notFound() : passThrough(upstream);
}
