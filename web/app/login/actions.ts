"use server";

import { redirect } from "next/navigation";

import { config } from "@/lib/config";
import { clearStaffToken, setStaffToken } from "@/lib/staff";

export type LoginState = { error: string | null };

/** Only places inside the dashboard: a `next` from the URL must not send people elsewhere. */
function safeNext(next: FormDataEntryValue | null): string {
  const path = typeof next === "string" ? next : "";
  return path.startsWith("/dashboard") && !path.startsWith("//") ? path : "/dashboard";
}

export async function logInStaff(_previous: LoginState, formData: FormData): Promise<LoginState> {
  const email = String(formData.get("email") ?? "").trim();
  const password = String(formData.get("password") ?? "");
  if (!email || !password) return { error: "Enter your email and password." };

  let response: Response;
  try {
    response = await fetch(`${config.supportApiUrl}/auth/login`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ email, password }),
      cache: "no-store",
    });
  } catch {
    return { error: "The support system can't be reached. Try again in a moment." };
  }
  if (response.status === 401) return { error: "Wrong email or password." };
  if (!response.ok) return { error: "Logging in failed. Try again in a moment." };

  const body = (await response.json()) as { access_token: string; expires_in: number };
  await setStaffToken(body.access_token, body.expires_in);
  redirect(safeNext(formData.get("next"))); // outside any try: redirect works by throwing
}

export async function logOutStaff(): Promise<void> {
  await clearStaffToken();
  redirect("/login");
}
