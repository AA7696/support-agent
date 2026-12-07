import Link from "next/link";
import { notFound } from "next/navigation";
import { Suspense } from "react";

import { LiveRefresh } from "@/components/live-refresh";
import { RunTraceView } from "@/components/trace-view";
import { ago, STATUS_LABELS, STATUS_STYLES } from "@/lib/format";
import {
  type ConversationDetail,
  NotFoundError,
  type RunTrace,
  type StaffMessage,
  staffGet,
} from "@/lib/staff";

// One conversation (Step 7.2): the chat on the left, every run's trace on the right, both
// re-rendered when the conversation's stream says something happened.

export default function ConversationPage({ params }: PageProps<"/dashboard/conversations/[id]">) {
  return (
    <main className="mx-auto w-full max-w-7xl px-6 py-6">
      <Link href="/dashboard" className="text-sm text-stone-500 hover:text-stone-800">
        ← Inbox
      </Link>
      <Suspense fallback={<div className="mt-4 h-96 animate-pulse rounded-xl bg-stone-100" />}>
        <Conversation params={params} />
      </Suspense>
    </main>
  );
}

async function Conversation({
  params,
}: {
  params: PageProps<"/dashboard/conversations/[id]">["params"];
}) {
  const { id } = await params;
  const from = `/dashboard/conversations/${id}`;
  let conversation: ConversationDetail;
  let runs: RunTrace[];
  try {
    [conversation, runs] = await Promise.all([
      staffGet<ConversationDetail>(`/conversations/${id}`, from),
      staffGet<RunTrace[]>(`/conversations/${id}/trace`, from),
    ]);
  } catch (error) {
    if (error instanceof NotFoundError) notFound(); // also another tenant's, or a bad id
    throw error;
  }
  return (
    <>
      <div className="mb-4 mt-2 flex flex-wrap items-center gap-3">
        <h1 className="text-lg font-semibold">{conversation.customer.name ?? conversation.customer.email}</h1>
        <span className="text-sm text-stone-500">{conversation.customer.email}</span>
        <span className={`rounded-full px-2 py-0.5 text-xs ring-1 ${STATUS_STYLES[conversation.status]}`}>
          {STATUS_LABELS[conversation.status]}
        </span>
        <span className="ml-auto">
          <LiveRefresh url={`/api/staff/conversations/${id}/events`} events={["run", "reply", "flag"]} />
        </span>
      </div>
      <div className="grid gap-6 lg:grid-cols-[minmax(0,2fr)_minmax(0,3fr)]">
        <section aria-label="Messages" className="space-y-3">
          {conversation.messages.map((m) => (
            <MessageBubble key={m.id} message={m} />
          ))}
        </section>
        <section aria-label="Trace" className="space-y-4">
          {runs.length === 0 ? (
            <p className="text-sm text-stone-500">No agent runs yet.</p>
          ) : (
            [...runs].reverse().map((run) => (
              <RunTraceView key={run.id} run={run} index={runs.indexOf(run) + 1} />
            ))
          )}
        </section>
      </div>
    </>
  );
}

const SENDER_LABELS: Record<StaffMessage["sender"], string> = {
  customer: "Customer",
  ai: "AI",
  staff: "Staff",
  system: "System",
};

function MessageBubble({ message }: { message: StaffMessage }) {
  const customer = message.sender === "customer";
  return (
    <div className={`flex flex-col ${customer ? "items-start" : "items-end"}`}>
      <span className="mb-0.5 text-[11px] text-stone-400">
        {SENDER_LABELS[message.sender]} · {ago(message.created_at)}
      </span>
      <p
        className={`max-w-[90%] whitespace-pre-wrap rounded-2xl px-3 py-2 text-sm ${
          customer ? "bg-white shadow-sm ring-1 ring-stone-200" : "bg-stone-800 text-white"
        }`}
      >
        {message.content}
      </p>
      {message.flag_reason && (
        <p className="mt-1 max-w-[90%] rounded-lg bg-rose-50 px-2 py-1 text-xs text-rose-700">
          ⚑ Flagged: {message.flag_reason}
        </p>
      )}
    </div>
  );
}
