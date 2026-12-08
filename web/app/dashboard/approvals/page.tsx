import { Suspense } from "react";

import { ApprovalCard } from "@/components/approval-card";
import { LiveRefresh } from "@/components/live-refresh";
import { type Approval, canHandle, staffGet } from "@/lib/staff";

// The approval queue (Step 7.3): every action the policy engine paused, oldest first, so
// the one that has waited longest is decided next. The tenant's inbox stream says when a
// conversation changes (a new pause, someone's decision), and the list is fetched again.

const FROM = "/dashboard/approvals";

export default function ApprovalsPage() {
  return (
    <main className="mx-auto w-full max-w-3xl px-6 py-6">
      <div className="mb-4 flex items-center justify-between">
        <h1 className="text-lg font-semibold">Waiting for approval</h1>
        <LiveRefresh url="/api/staff/inbox/events" events={["conversation"]} />
      </div>
      <Suspense fallback={<div className="h-48 animate-pulse rounded-xl bg-stone-100" />}>
        <Queue />
      </Suspense>
    </main>
  );
}

async function Queue() {
  const [approvals, canDecide] = await Promise.all([
    staffGet<Approval[]>("/approvals?status=pending&limit=100", FROM),
    canHandle(),
  ]);
  if (approvals.length === 0) {
    return (
      <p className="rounded-xl border border-dashed border-stone-300 px-4 py-10 text-center text-sm text-stone-500">
        Nothing is waiting for a decision.
      </p>
    );
  }
  return (
    <div className="space-y-3">
      {approvals.map((approval) => (
        <ApprovalCard key={approval.id} approval={approval} canDecide={canDecide} from={FROM} />
      ))}
    </div>
  );
}
