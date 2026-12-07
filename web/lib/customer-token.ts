import "server-only";

import { SignJWT } from "jose";

import { config } from "./config";

// What the shop's backend does for its chat widget (D-040): vouch for the logged-in
// customer with a short-lived token signed with the secret it shares with support-api.
// One is made for each request to support-api, so it never needs to reach the browser.

const LIFETIME_SECONDS = 10 * 60;

export async function customerToken(email: string, name?: string): Promise<string> {
  const claims: Record<string, string> = { tenant: config.tenantSlug };
  if (name) claims.name = name;
  return new SignJWT(claims)
    .setProtectedHeader({ alg: "HS256" })
    .setSubject(email.trim().toLowerCase())
    .setAudience("customer")
    .setIssuedAt()
    .setExpirationTime(`${LIFETIME_SECONDS}s`)
    .sign(new TextEncoder().encode(config.customerTokenSecret()));
}
