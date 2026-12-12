import "server-only";

import { io } from "next/cache";
import { cookies } from "next/headers";
import { cache } from "react";
import { redirect } from "next/navigation";

import { config } from "./config";

// The staff side (Step 7.2, D-042). The staff login token from support-api lives in an
// httpOnly cookie, so no script on the page can read it (settles O-8). This server sends
// it on as a Bearer token; support-api checks it on every request. The cookie lasts as
// long as the token: when support-api says 401, the token has expired.

const COOKIE = "staff_session";

export async function staffToken(): Promise<string | null> {
  return (await cookies()).get(COOKIE)?.value ?? null;
}

export async function setStaffToken(token: string, maxAgeSeconds: number): Promise<void> {
  (await cookies()).set(COOKIE, token, {
    httpOnly: true,
    sameSite: "lax",
    secure: process.env.NODE_ENV === "production",
    path: "/",
    maxAge: maxAgeSeconds,
  });
}

export async function clearStaffToken(): Promise<void> {
  (await cookies()).delete(COOKIE);
}

/** A request to support-api as the logged-in staff member, or null if not logged in. */
export async function asStaff(path: string, init: RequestInit = {}): Promise<Response | null> {
  const token = await staffToken();
  if (!token) return null;
  // partialPrefetching lets cookies() resolve during a prefetch's prerender, and fetch
  // reads the clock. A staff request always belongs to the real request, so stop the
  // prerender here (otherwise: "unstable value Date.now() while prerendering").
  await io();
  const headers = new Headers(init.headers);
  headers.set("Authorization", `Bearer ${token}`);
  return fetch(`${config.supportApiUrl}${path}`, { ...init, headers, cache: "no-store" });
}

/** For pages: the JSON answer, or a redirect to the login page (not logged in, or the
 * token expired). `from` is where to come back to after logging in. */
export async function staffGet<T>(path: string, from: string): Promise<T> {
  const response = await asStaff(path);
  if (!response || response.status === 401) {
    redirect(`/login?next=${encodeURIComponent(from)}${response ? "&expired=1" : ""}`);
  }
  if (response.status === 404) {
    throw new NotFoundError(path);
  }
  if (!response.ok) {
    throw new Error(`support-api ${path}: ${response.status}`);
  }
  return response.json() as Promise<T>;
}

export class NotFoundError extends Error {}

const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;

export function isUuid(value: unknown): value is string {
  return typeof value === "string" && UUID.test(value);
}

/** What a change sent to support-api came to: its JSON, or the error to show (Step 7.3). */
export type Sent<T> = { ok: true; body: T } | { ok: false; status: number; error: string };

/** For Server Actions: a POST as the logged-in staff member. Not logged in, or the token
 * expired: a redirect to the login page, as for pages. Any other refusal comes back as
 * support-api's own message ("Asha is handling this conversation"). */
export async function staffPost<T>(path: string, body: unknown, from: string): Promise<Sent<T>> {
  let response: Response | null;
  try {
    response = await asStaff(path, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body ?? {}),
    });
  } catch {
    return { ok: false, status: 503, error: "The support system can't be reached. Try again." };
  }
  if (!response || response.status === 401) {
    redirect(`/login?next=${encodeURIComponent(from)}${response ? "&expired=1" : ""}`);
  }
  const json = await response.json().catch(() => null);
  if (response.ok) return { ok: true, body: json as T };
  const message = json?.error?.message ?? json?.detail?.[0]?.msg ?? `Failed (${response.status})`;
  return { ok: false, status: response.status, error: String(message) };
}

export const CAN_HANDLE = "conversations:handle";

/** Who is logged in, asked once per request however many components want it. */
export const getMe = cache(() => staffGet<Me>("/auth/me", "/dashboard"));

/** Whether the logged-in staff member may act (decide, take over, reply). The buttons
 * follow it; support-api checks it again on every request. */
export async function canHandle(): Promise<boolean> {
  return (await getMe()).permissions.includes(CAN_HANDLE);
}

// --- What support-api returns --------------------------------------------------------------

export type ConversationStatus = "ai_handling" | "needs_approval" | "human_handling" | "resolved";

export type Me = {
  id: string;
  email: string;
  name: string;
  role: "admin" | "agent" | "viewer";
  permissions: string[];
};

export type StaffRef = { id: string; name: string };

export type Customer = { id: string; email: string; name: string | null };

export type ConversationSummary = {
  id: string;
  subject: string | null;
  status: ConversationStatus;
  customer: Customer;
  // Who took it over (Step 7.3); null while human_handling means nobody has claimed it.
  assigned_user: StaffRef | null;
  last_message_at: string;
  created_at: string;
  flagged: boolean;
};

export type StaffMessage = {
  id: string;
  sender: "customer" | "ai" | "staff" | "system";
  author: StaffRef | null;
  content: string;
  created_at: string;
  flag_reason: string | null;
};

export type ConversationDetail = ConversationSummary & { messages: StaffMessage[] };

export type Span = {
  id: string;
  parent_id: string | null;
  position: number;
  kind: "run" | "layer" | "model" | "tool";
  name: string;
  agent: string;
  started_at: string | null;
  seconds: number;
  model: string | null;
  input_tokens: number;
  cached_tokens: number;
  output_tokens: number;
  cost_micro_usd: number;
  details: Record<string, unknown>;
};

export type RunTrace = {
  id: string;
  trigger_message_id: string | null;
  status: string;
  error: string | null;
  input_tokens: number;
  output_tokens: number;
  cost_micro_usd: number;
  resumes: number;
  unsent_reply: string | null; // finished after a takeover: not sent (Step 7.3)
  created_at: string;
  started_at: string | null;
  finished_at: string | null;
  spans: Span[];
};

export type Approval = {
  id: string;
  conversation_id: string;
  agent_run_id: string;
  agent_name: string;
  tool_name: string;
  subject: string;
  arguments: Record<string, unknown>;
  policy_rule: string;
  policy_reason: string;
  status: "pending" | "approved" | "edited" | "rejected";
  created_at: string;
  customer: Customer | null;
};
