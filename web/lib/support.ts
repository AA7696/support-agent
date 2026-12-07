import "server-only";

import { config } from "./config";
import { customerToken } from "./customer-token";
import { getCustomer } from "./session";

// Calls to support-api on behalf of the logged-in customer (D-041). The browser talks only
// to this site; this server adds a fresh customer token and passes the request on, so the
// token and the secret behind it never reach the browser, and no CORS is needed.

const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;

export function isUuid(value: string): boolean {
  return UUID.test(value);
}

export function notLoggedIn(): Response {
  return Response.json(
    { error: { code: "not_logged_in", message: "Log in to chat with support" } },
    { status: 401 },
  );
}

/** The request to support-api with the customer's token, or null if nobody is logged in. */
export async function asCustomer(path: string, init: RequestInit = {}): Promise<Response | null> {
  const customer = await getCustomer();
  if (!customer) return null;
  const headers = new Headers(init.headers);
  headers.set("Authorization", `Bearer ${await customerToken(customer.email, customer.name)}`);
  return fetch(`${config.supportApiUrl}/public/${config.tenantSlug}${path}`, {
    ...init,
    headers,
    cache: "no-store",
  });
}

/** support-api's answer, passed back as it came (status and JSON body). */
export async function passBack(response: Response): Promise<Response> {
  return new Response(await response.text(), {
    status: response.status,
    headers: { "Content-Type": response.headers.get("Content-Type") ?? "application/json" },
  });
}
