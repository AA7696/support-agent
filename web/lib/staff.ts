import "server-only";

import { cookies } from "next/headers";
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

// --- What support-api returns --------------------------------------------------------------

export type ConversationStatus = "ai_handling" | "needs_approval" | "human_handling" | "resolved";

export type Me = {
  id: string;
  email: string;
  name: string;
  role: "admin" | "agent" | "viewer";
  permissions: string[];
};

export type ConversationSummary = {
  id: string;
  subject: string | null;
  status: ConversationStatus;
  customer: { id: string; email: string; name: string | null };
  last_message_at: string;
  created_at: string;
  flagged: boolean;
};

export type StaffMessage = {
  id: string;
  sender: "customer" | "ai" | "staff" | "system";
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
  created_at: string;
  started_at: string | null;
  finished_at: string | null;
  spans: Span[];
};
