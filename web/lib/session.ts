import "server-only";

import { jwtVerify, SignJWT } from "jose";
import { io } from "next/cache";
import { cookies } from "next/headers";
import { cache } from "react";

import { config } from "./config";

// The mock shop's login (D-041): who is logged in, kept in a signed, httpOnly cookie.
// Signed so the browser can't change the email in it; httpOnly so page scripts can't
// read it. There are no passwords: this stands in for the shop's real login.

const COOKIE = "store_session";
const LIFETIME_SECONDS = 8 * 60 * 60;

export type Customer = { email: string; name: string };

function key(): Uint8Array {
  return new TextEncoder().encode(config.sessionSecret());
}

// cache(): the page asks in several places; the cookie is checked once per request.
export const getCustomer = cache(async (): Promise<Customer | null> => {
  const token = (await cookies()).get(COOKIE)?.value;
  if (!token) return null;
  // jwtVerify reads the clock (expiry), and partialPrefetching can resolve cookies()
  // during a prefetch's prerender: who is logged in belongs to the real request.
  await io();
  try {
    const { payload } = await jwtVerify(token, key(), { algorithms: ["HS256"], audience: "store" });
    if (typeof payload.sub !== "string" || typeof payload.name !== "string") return null;
    return { email: payload.sub, name: payload.name };
  } catch {
    return null; // expired or tampered with: logged out
  }
});

export async function setCustomer(customer: Customer): Promise<void> {
  const token = await new SignJWT({ name: customer.name })
    .setProtectedHeader({ alg: "HS256" })
    .setSubject(customer.email)
    .setAudience("store")
    .setIssuedAt()
    .setExpirationTime(`${LIFETIME_SECONDS}s`)
    .sign(key());
  (await cookies()).set(COOKIE, token, {
    httpOnly: true,
    sameSite: "lax",
    secure: process.env.NODE_ENV === "production",
    path: "/",
    maxAge: LIFETIME_SECONDS,
  });
}

export async function clearCustomer(): Promise<void> {
  (await cookies()).delete(COOKIE);
}
