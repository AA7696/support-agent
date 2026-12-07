"use server";

import { refresh } from "next/cache";

import { clearCustomer, setCustomer } from "@/lib/session";
import { DEMO_CUSTOMERS } from "@/lib/store";

// The mock login (D-041). Server Actions: they run on this server when the form is
// submitted, so they can set the httpOnly cookie.

export async function logIn(formData: FormData): Promise<void> {
  const email = String(formData.get("email") ?? "");
  // Only the store's own customers: the cookie is what the support chat trusts.
  const customer = DEMO_CUSTOMERS.find((c) => c.email === email);
  if (!customer) return;
  await setCustomer(customer);
  refresh();
}

export async function logOut(): Promise<void> {
  await clearCustomer();
  refresh();
}
