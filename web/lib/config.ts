import "server-only";

// Settings for the store page's server side. These are secrets and internal addresses:
// `server-only` makes the build fail if a client component ever imports this file.

function required(name: string): string {
  const value = process.env[name];
  if (!value) {
    throw new Error(`${name} is not set. Copy web/.env.example to web/.env.local and fill it in.`);
  }
  return value;
}

export const config = {
  // The shop's own system (store_api): products and orders, with the shop's service token.
  storeApiUrl: process.env.STORE_API_URL ?? "http://127.0.0.1:8001",
  storeApiToken: () => required("STORE_API_TOKEN"),
  // Our support system, and the shop as it knows it.
  supportApiUrl: process.env.SUPPORT_API_URL ?? "http://127.0.0.1:8002",
  tenantSlug: process.env.TENANT_SLUG ?? "demo-store",
  // Shared with support-api: signs customer tokens (D-040).
  customerTokenSecret: () => required("CUSTOMER_TOKEN_SECRET"),
  // Signs this site's own login cookie. Never leaves this server.
  sessionSecret: () => required("SESSION_SECRET"),
};
