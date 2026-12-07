import { asCustomer, isUuid, notLoggedIn, passBack } from "@/lib/support";

// GET /api/chat/conversations/{id}: the customer's conversation so far (for a reload).
export async function GET(_request: Request, ctx: RouteContext<"/api/chat/conversations/[id]">) {
  const { id } = await ctx.params;
  if (!isUuid(id)) {
    return Response.json({ error: { code: "not_found", message: "No such conversation" } }, { status: 404 });
  }
  const response = await asCustomer(`/conversations/${id}`);
  return response ? passBack(response) : notLoggedIn();
}
