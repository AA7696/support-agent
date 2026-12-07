import { Suspense } from "react";

import { ChatWidget } from "@/components/chat-widget";
import { getCustomer } from "@/lib/session";
import { DEMO_CUSTOMERS, listOrders, listProducts, rupees } from "@/lib/store";

import { logIn, logOut } from "./actions";

// The mock shop (Step 7.1). The page is a server component: the frame below is ready at
// once, and each part that needs the login cookie or store-api streams in inside its own
// <Suspense> (Cache Components: per-request data must sit behind a boundary).

export default function StorePage() {
  return (
    <div className="mx-auto w-full max-w-5xl flex-1 px-6 py-8">
      <header className="mb-8 flex items-center justify-between gap-4">
        <div>
          <h1 className="text-2xl font-bold tracking-tight">Demo Store</h1>
          <p className="text-sm text-stone-500">Electronics, home and everyday things</p>
        </div>
        <Suspense fallback={<p className="text-sm text-stone-400">…</p>}>
          <Account />
        </Suspense>
      </header>

      <Suspense fallback={<Placeholder text="Loading your orders…" />}>
        <YourOrders />
      </Suspense>

      <h2 className="mb-3 mt-10 text-lg font-semibold">Products</h2>
      <Suspense fallback={<Placeholder text="Loading products…" />}>
        <Products />
      </Suspense>

      <Suspense>
        <Chat />
      </Suspense>
    </div>
  );
}

async function Account() {
  const customer = await getCustomer();
  if (customer) {
    return (
      <form action={logOut} className="flex items-center gap-3 text-sm">
        <span>
          Logged in as <strong>{customer.name}</strong>
        </span>
        <button className="rounded-lg border border-stone-300 px-3 py-1.5 hover:bg-stone-100">Log out</button>
      </form>
    );
  }
  return (
    <form action={logIn} className="flex items-center gap-2 text-sm">
      <label htmlFor="email" className="text-stone-500">
        Log in as
      </label>
      <select id="email" name="email" className="rounded-lg border border-stone-300 bg-white px-2 py-1.5">
        {DEMO_CUSTOMERS.map((c) => (
          <option key={c.email} value={c.email}>
            {c.name}
          </option>
        ))}
      </select>
      <button className="rounded-lg bg-stone-900 px-3 py-1.5 font-medium text-white hover:bg-stone-700">Log in</button>
    </form>
  );
}

async function YourOrders() {
  const customer = await getCustomer();
  if (!customer) {
    return <Placeholder text="Log in to see your orders and chat with support." />;
  }
  const orders = await listOrders(customer.email);
  return (
    <section>
      <h2 className="mb-3 text-lg font-semibold">Your orders</h2>
      {orders.length === 0 ? (
        <Placeholder text="No orders yet." />
      ) : (
        <ul className="divide-y divide-stone-200 overflow-hidden rounded-xl border border-stone-200 bg-white">
          {orders.map((o) => (
            <li key={o.order_number} className="flex items-center justify-between gap-4 px-4 py-3 text-sm">
              <div>
                <p className="font-mono font-medium">{o.order_number}</p>
                <p className="text-stone-500">
                  {new Date(o.placed_at).toLocaleDateString("en-IN", { dateStyle: "medium" })} ·{" "}
                  {o.item_count} {o.item_count === 1 ? "item" : "items"}
                </p>
              </div>
              <div className="text-right">
                <p className="font-medium">{rupees(o.total_paise)}</p>
                <StatusBadge status={o.status} />
              </div>
            </li>
          ))}
        </ul>
      )}
    </section>
  );
}

async function Products() {
  const products = await listProducts();
  return (
    <ul className="grid grid-cols-2 gap-4 sm:grid-cols-3 lg:grid-cols-4">
      {products.map((p) => (
        <li key={p.sku} className="rounded-xl border border-stone-200 bg-white p-4">
          <div className="mb-3 flex aspect-square items-center justify-center rounded-lg bg-stone-100 text-3xl font-semibold text-stone-300">
            {p.name.charAt(0)}
          </div>
          <p className="text-sm font-medium leading-snug">{p.name}</p>
          <p className="mt-1 text-sm text-stone-600">{rupees(p.price_paise)}</p>
        </li>
      ))}
    </ul>
  );
}

async function Chat() {
  const customer = await getCustomer();
  if (!customer) return null;
  return <ChatWidget email={customer.email} firstName={customer.name.split(" ")[0]} />;
}

const STATUS_STYLES: Record<string, string> = {
  delivered: "bg-emerald-50 text-emerald-700",
  shipped: "bg-sky-50 text-sky-700",
  processing: "bg-amber-50 text-amber-700",
  pending_payment: "bg-stone-100 text-stone-600",
  cancelled: "bg-rose-50 text-rose-700",
};

function StatusBadge({ status }: { status: string }) {
  return (
    <span className={`mt-1 inline-block rounded-full px-2 py-0.5 text-xs ${STATUS_STYLES[status] ?? "bg-stone-100"}`}>
      {status.replace("_", " ")}
    </span>
  );
}

function Placeholder({ text }: { text: string }) {
  return <p className="rounded-xl border border-dashed border-stone-300 px-4 py-6 text-center text-sm text-stone-500">{text}</p>;
}
