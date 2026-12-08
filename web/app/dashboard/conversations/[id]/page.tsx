import Link from "next/link";
import { notFound } from "next/navigation";
import { Suspense } from "react";

import { ApprovalCard } from "@/components/approval-card";
import { LiveRefresh } from "@/components/live-refresh";
import { StaffChat } from "@/components/staff-chat";
import { RunTraceView } from "@/components/trace-view";
import { STATUS_LABELS, STATUS_STYLES } from "@/lib/format";
import {
  type Approval,
  CAN_HANDLE,
  type ConversationDetail,
  getMe,
  type Me,
  NotFoundError,
  type RunTrace,
  staffGet,
} from "@/lib/staff";

// One conversation (Step 7.2): the chat on the left, every run's trace on the right, both
// re-rendered when the conversation's stream says something happened. Step 7.3 adds what
// staff can do: take over, reply, hand back, resolve, and decide its pending approvals.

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
  let approvals: Approval[];
  let me: Me;
  try {
    [conversation, runs, approvals, me] = await Promise.all([
      staffGet<ConversationDetail>(`/conversations/${id}`, from),
      staffGet<RunTrace[]>(`/conversations/${id}/trace`, from),
      staffGet<Approval[]>(`/approvals?status=pending&conversation_id=${encodeURIComponent(id)}`, from),
      getMe(),
    ]);
  } catch (error) {
    if (error instanceof NotFoundError) notFound(); // also another tenant's, or a bad id
    throw error;
  }
  const canAct = me.permissions.includes(CAN_HANDLE);
  return (
    <>
      <div className="mb-4 mt-2 flex flex-wrap items-center gap-3">
        <h1 className="text-lg font-semibold">{conversation.customer.name ?? conversation.customer.email}</h1>
        <span className="text-sm text-stone-500">{conversation.customer.email}</span>
        <span className={`rounded-full px-2 py-0.5 text-xs ring-1 ${STATUS_STYLES[conversation.status]}`}>
          {STATUS_LABELS[conversation.status]}
        </span>
        <span className="ml-auto">
          <LiveRefresh
            url={`/api/staff/conversations/${id}/events`}
            events={["run", "reply", "flag", "message"]}
          />
        </span>
      </div>
      <div className="grid gap-6 lg:grid-cols-[minmax(0,2fr)_minmax(0,3fr)]">
        <div className="space-y-4">
          {approvals.map((approval) => (
            <ApprovalCard
              key={approval.id}
              approval={approval}
              canDecide={canAct}
              from={from}
              showCustomer={false}
            />
          ))}
          <StaffChat conversation={conversation} meId={me.id} canAct={canAct} />
        </div>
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
