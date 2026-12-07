import "server-only";

// Passing an SSE stream from support-api through to the browser (Steps 7.1 and 7.2).

/** The headers to send upstream: the stream type and, on a reconnect, Last-Event-ID. */
export function upstreamHeaders(request: Request): Record<string, string> {
  const headers: Record<string, string> = { Accept: "text/event-stream" };
  const lastEventId = request.headers.get("Last-Event-ID");
  if (lastEventId) headers["Last-Event-ID"] = lastEventId;
  return headers;
}

/** support-api's stream, byte for byte; an error answer is passed back as it came. */
export async function passThrough(upstream: Response): Promise<Response> {
  if (!upstream.ok || !upstream.body) {
    return new Response(await upstream.text(), {
      status: upstream.status,
      headers: { "Content-Type": upstream.headers.get("Content-Type") ?? "application/json" },
    });
  }
  return new Response(upstream.body, {
    headers: {
      "Content-Type": "text/event-stream",
      "Cache-Control": "no-cache, no-transform",
      "X-Accel-Buffering": "no", // tell proxies not to hold events back
    },
  });
}

export function notFound(): Response {
  return Response.json({ error: { code: "not_found", message: "Not found" } }, { status: 404 });
}

export function staffLoginRequired(): Response {
  return Response.json(
    { error: { code: "not_logged_in", message: "Log in to the dashboard" } },
    { status: 401 },
  );
}
