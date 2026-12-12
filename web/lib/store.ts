import "server-only";

import { io } from "next/cache";

import { config } from "./config";

// The shop's own data, read from store_api with the shop's service token. Only this
// server holds the token; the browser gets finished HTML.

export type Product = { sku: string; name: string; price_paise: number; currency: string };

export type OrderSummary = {
  order_number: string;
  status: string;
  total_paise: number;
  currency: string;
  placed_at: string;
  item_count: number;
};

// Customers from the store's seed data, for the mock login picker. A real shop has its
// own accounts; store_api has no customer list on purpose.
export const DEMO_CUSTOMERS = [
  { email: "riya.sharma@example.com", name: "Riya Sharma" },
  { email: "arjun.mehta@example.com", name: "Arjun Mehta" },
  { email: "kabir.singh@example.com", name: "Kabir Singh" },
  { email: "meera.iyer@example.com", name: "Meera Iyer" },
  { email: "rohan.das@example.com", name: "Rohan Das" },
  { email: "priya.nair@example.com", name: "Priya Nair" },
];

async function storeGet<T>(path: string): Promise<T> {
  // Store data is live (no-store), and fetch reads the clock. Without a cookie in front
  // of it (the product list), the prerender would reach the fetch: stop it here, so the
  // read belongs to the real request (otherwise: "unstable value Date.now()").
  await io();
  const response = await fetch(`${config.storeApiUrl}${path}`, {
    headers: { Authorization: `Bearer ${config.storeApiToken()}` },
    cache: "no-store",
  });
  if (!response.ok) {
    throw new Error(`store-api ${path}: ${response.status}`);
  }
  return response.json() as Promise<T>;
}

export function listProducts(): Promise<Product[]> {
  return storeGet<Product[]>("/products");
}

export function listOrders(email: string): Promise<OrderSummary[]> {
  return storeGet<OrderSummary[]>(`/orders?email=${encodeURIComponent(email)}`);
}

export function rupees(paise: number): string {
  return new Intl.NumberFormat("en-IN", {
    style: "currency",
    currency: "INR",
    maximumFractionDigits: paise % 100 === 0 ? 0 : 2,
  }).format(paise / 100);
}
