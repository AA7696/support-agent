import { asCustomer, isUuid, notLoggedIn, passBack } from "@/lib/support";

// POST /api/chat/messages {content, conversation_id?} → support-api, as the logged-in customer.
export async function POST(request: Request) {
  const body = (await request.json().catch(() => null)) as {
    content?: unknown;
    conversation_id?: unknown;
  } | null;
  const content = typeof body?.content === "string" ? body.content.trim() : "";
  const conversationId = body?.conversation_id;
  if (!content || (conversationId != null && !(typeof conversationId === "string" && isUuid(conversationId)))) {
    return Response.json(
      { error: { code: "bad_request", message: "Send a message" } },
      { status: 400 },
    );
  }
  const response = await asCustomer("/messages", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ content, conversation_id: conversationId ?? null }),
  });
  return response ? passBack(response) : notLoggedIn();
}
