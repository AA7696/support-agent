"use server";

import { refresh } from "next/cache";

import { isUuid, staffPost } from "@/lib/staff";

// What staff do on the dashboard (Step 7.3, D-043), as Server Actions: the browser posts
// to this site, and the server sends the request on to support-api with the staff token
// from the httpOnly cookie. support-api decides; these only pass its answer back. After
// a change, refresh() renders the current page again with the api's new data.
//
// Next.js checks that a Server Action's request comes from this site (the Origin header),
// so another site can't make a logged-in staff member's browser call these.

export type ActionResult = { error: string | null; done?: boolean };

const IDLE: ActionResult = { error: null };

/** Approve, edit (a lower refund) or reject, from the queue or a conversation's page. */
export async function decide(_previous: ActionResult, formData: FormData): Promise<ActionResult> {
  const approvalId = formData.get("approval_id");
  const action = formData.get("action");
  const from = String(formData.get("from") ?? "/dashboard/approvals");
  if (!isUuid(approvalId)) return { error: "Unknown approval." };
  if (action !== "approve" && action !== "edit" && action !== "reject") {
    return { error: "Unknown decision." };
  }
  const note = String(formData.get("note") ?? "").trim();
  const body: Record<string, unknown> = { action, note };
  if (action === "edit") {
    const amount = Number(formData.get("amount_rupees"));
    if (!Number.isFinite(amount) || amount <= 0) return { error: "Enter the amount to refund." };
    body.amount_rupees = amount.toFixed(2);
  }
  if (action === "reject" && !note) return { error: "Say why: the customer is told." };

  const sent = await staffPost(`/approvals/${approvalId}/decision`, body, from);
  refresh(); // also after a 409: show what the other person decided
  if (!sent.ok) {
    return { error: sent.status === 409 ? `${sent.error}. The page now shows their decision.` : sent.error };
  }
  return { ...IDLE, done: true };
}

type Change = "take-over" | "hand-back" | "resolve";

async function change(conversationId: string, what: Change): Promise<ActionResult> {
  if (!isUuid(conversationId)) return { error: "Unknown conversation." };
  const from = `/dashboard/conversations/${conversationId}`;
  const sent = await staffPost(`/conversations/${conversationId}/${what}`, {}, from);
  refresh();
  return sent.ok ? IDLE : { error: sent.error };
}

export async function takeOver(conversationId: string): Promise<ActionResult> {
  return change(conversationId, "take-over");
}

export async function handBack(conversationId: string): Promise<ActionResult> {
  return change(conversationId, "hand-back");
}

export async function resolve(conversationId: string): Promise<ActionResult> {
  return change(conversationId, "resolve");
}

/** A staff reply. The chat shows it at once (optimistically); this makes it real. */
export async function sendReply(conversationId: string, content: string): Promise<ActionResult> {
  if (!isUuid(conversationId)) return { error: "Unknown conversation." };
  const text = content.trim();
  if (!text) return { error: "Write a reply first." };
  if (text.length > 4000) return { error: "Keep it under 4,000 characters." };
  const from = `/dashboard/conversations/${conversationId}`;
  const sent = await staffPost(`/conversations/${conversationId}/messages`, { content: text }, from);
  refresh();
  return sent.ok ? IDLE : { error: sent.error };
}
