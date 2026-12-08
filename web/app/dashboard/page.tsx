import Link from "next/link";
import { Suspense } from "react";

import { LiveRefresh } from "@/components/live-refresh";
import { ago, STATUS_LABELS, STATUS_STYLES } from "@/lib/format";
import { type ConversationSummary, staffGet } from "@/lib/staff";

// The inbox (Step 7.2): the latest conversations, by tab, kept current by the tenant's
// inbox stream. The list is rendered on the server; LiveRefresh re-renders it on change.

const TABS = {
  open: { label: "Open", query: "status=ai_handling&status=needs_approval&status=human_handling" },
  approval: { label: "Needs approval", query: "status=needs_approval" },
  person: { label: "With a person", query: "status=human_handling" },
  flagged: { label: "Flagged", query: "flagged=true" },
  resolved: { label: "Resolved", query: "status=resolved" },
} as const;

type Tab = keyof typeof TABS;

function tabOf(value: unknown): Tab {
  return typeof value === "string" && value in TABS ? (value as Tab) : "open";
}

export default function InboxPage({ searchParams }: PageProps<"/dashboard">) {
  return (
    <main className="mx-auto w-full max-w-5xl px-6 py-6">
      <div className="mb-4 flex items-center justify-between">
        <h1 className="text-lg font-semibold">Inbox</h1>
        <LiveRefresh url="/api/staff/inbox/events" events={["conversation"]} />
      </div>
      <Suspense fallback={<Skeleton />}>
        <Inbox searchParams={searchParams} />
      </Suspense>
    </main>
  );
}

async function Inbox({ searchParams }: { searchParams: PageProps<"/dashboard">["searchParams"] }) {
  const tab = tabOf((await searchParams).tab);
  const conversations = await staffGet<ConversationSummary[]>(
    `/conversations?limit=50&${TABS[tab].query}`,
    `/dashboard?tab=${tab}`,
  );
  return (
    <>
      <nav className="mb-4 flex gap-1 border-b border-stone-200 text-sm">
        {(Object.keys(TABS) as Tab[]).map((key) => (
          <Link
            key={key}
            href={`/dashboard?tab=${key}`}
            className={`-mb-px border-b-2 px-3 py-2 ${
              key === tab
                ? "border-stone-900 font-medium text-stone-900"
                : "border-transparent text-stone-500 hover:text-stone-800"
            }`}
          >
            {TABS[key].label}
          </Link>
        ))}
      </nav>
      {conversations.length === 0 ? (
        <p className="rounded-xl border border-dashed border-stone-300 px-4 py-10 text-center text-sm text-stone-500">
          Nothing here right now.
        </p>
      ) : (
        <ul className="divide-y divide-stone-200 overflow-hidden rounded-xl border border-stone-200 bg-white">
          {conversations.map((c) => (
            <li key={c.id}>
              <Link
                href={`/dashboard/conversations/${c.id}`}
                className="flex items-center gap-4 px-4 py-3 hover:bg-stone-50"
              >
                <div className="min-w-0 flex-1">
                  <p className="truncate text-sm font-medium">
                    {c.customer.name ?? c.customer.email}
                    <span className="ml-2 font-normal text-stone-400">{c.customer.email}</span>
                  </p>
                  <p className="truncate text-sm text-stone-600">{c.subject ?? "(no subject)"}</p>
                </div>
                {c.flagged && (
                  <span className="rounded-full bg-rose-50 px-2 py-0.5 text-xs font-medium text-rose-700 ring-1 ring-rose-200">
                    ⚑ Flagged
                  </span>
                )}
                {c.status === "human_handling" && <Owner name={c.assigned_user?.name ?? null} />}
                <span className={`rounded-full px-2 py-0.5 text-xs ring-1 ${STATUS_STYLES[c.status]}`}>
                  {STATUS_LABELS[c.status]}
                </span>
                <span className="w-24 text-right text-xs text-stone-500">{ago(c.last_message_at)}</span>
              </Link>
            </li>
          ))}
        </ul>
      )}
    </>
  );
}

/** Who has a conversation that is with a person (Step 7.3). "Unclaimed": the agents
 * handed it over and nobody has taken it yet, so it stands out. */
function Owner({ name }: { name: string | null }) {
  return name ? (
    <span className="text-xs text-violet-700">{name}</span>
  ) : (
    <span className="rounded-full bg-amber-100 px-2 py-0.5 text-xs font-medium text-amber-900">
      Unclaimed
    </span>
  );
}

function Skeleton() {
  return <div className="h-64 animate-pulse rounded-xl bg-stone-100" />;
}
