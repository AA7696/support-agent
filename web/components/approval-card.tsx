"use client";

// One action waiting for a person (Step 7.3): what the agent wants to do, why the policy
// stopped it, and the three decisions. Not optimistic on purpose (D-043): someone else may
// decide it first, and "Approved ✓" taken back a second later is worse than a short wait.
// While the request runs the buttons are disabled; a 409 says who got there first.

import Link from "next/link";
import { useActionState, useState } from "react";

import { type ActionResult, decide } from "@/app/dashboard/actions";
import { ago } from "@/lib/format";
import type { Approval } from "@/lib/staff";

const REFUND_TOOL = "issue_refund";

function rupees(paise: unknown): string | null {
  return typeof paise === "number" ? `₹${(paise / 100).toLocaleString("en-IN")}` : null;
}

type Props = { approval: Approval; canDecide: boolean; from: string; showCustomer?: boolean };

export function ApprovalCard({ approval, canDecide, from, showCustomer = true }: Props) {
  const [state, action, pending] = useActionState<ActionResult, FormData>(decide, { error: null });
  const [mode, setMode] = useState<"buttons" | "edit" | "reject">("buttons");
  const refund = approval.tool_name === REFUND_TOOL;
  const asked = rupees(approval.arguments.amount_paise);

  return (
    <article className="rounded-xl border border-amber-200 bg-white p-4 shadow-sm">
      <header className="flex flex-wrap items-baseline gap-x-3 gap-y-1">
        <span className="font-medium">
          {approval.tool_name.replaceAll("_", " ")} · {approval.subject}
        </span>
        {asked && <span className="text-sm font-semibold text-stone-900">{asked}</span>}
        <span className="ml-auto text-xs text-stone-500" title={approval.created_at}>
          waiting {ago(approval.created_at).replace(" ago", "")}
        </span>
      </header>

      {showCustomer && approval.customer && (
        <p className="mt-1 text-sm text-stone-600">
          {approval.customer.name ?? approval.customer.email}{" "}
          <Link
            href={`/dashboard/conversations/${approval.conversation_id}`}
            className="text-stone-500 underline decoration-stone-300 hover:text-stone-800"
          >
            open conversation
          </Link>
        </p>
      )}

      <dl className="mt-3 grid grid-cols-[7rem_1fr] gap-x-3 gap-y-1 text-sm">
        <dt className="text-stone-500">Policy rule</dt>
        <dd>
          <code className="rounded bg-amber-50 px-1 text-amber-900">{approval.policy_rule}</code>
        </dd>
        <dt className="text-stone-500">Why it stopped</dt>
        <dd>{approval.policy_reason}</dd>
        <dt className="text-stone-500">Asked by</dt>
        <dd>{approval.agent_name.replaceAll("_", " ")}</dd>
        <dt className="text-stone-500">Arguments</dt>
        <dd>
          <code className="break-all text-xs text-stone-700">{JSON.stringify(approval.arguments)}</code>
        </dd>
      </dl>

      {canDecide ? (
        <form action={action} className="mt-4 space-y-2">
          <input type="hidden" name="approval_id" value={approval.id} />
          <input type="hidden" name="from" value={from} />
          {mode === "buttons" && (
            <div className="flex flex-wrap gap-2">
              <button
                name="action"
                value="approve"
                disabled={pending}
                className="rounded-lg bg-emerald-700 px-3 py-1.5 text-sm font-medium text-white hover:bg-emerald-800 disabled:opacity-50"
              >
                {pending ? "Saving…" : "Approve"}
              </button>
              {refund && (
                <button
                  type="button"
                  onClick={() => setMode("edit")}
                  disabled={pending}
                  className="rounded-lg border border-stone-300 px-3 py-1.5 text-sm hover:bg-stone-50 disabled:opacity-50"
                >
                  Edit amount
                </button>
              )}
              <button
                type="button"
                onClick={() => setMode("reject")}
                disabled={pending}
                className="rounded-lg border border-rose-300 px-3 py-1.5 text-sm text-rose-700 hover:bg-rose-50 disabled:opacity-50"
              >
                Reject
              </button>
            </div>
          )}
          {mode === "edit" && (
            <div className="flex flex-wrap items-center gap-2 text-sm">
              <label className="flex items-center gap-1">
                Refund ₹
                <input
                  name="amount_rupees"
                  type="number"
                  min="1"
                  step="0.01"
                  required
                  autoFocus
                  className="w-28 rounded-lg border border-stone-300 px-2 py-1"
                />
              </label>
              <input
                name="note"
                placeholder="Note (optional)"
                maxLength={500}
                className="min-w-40 flex-1 rounded-lg border border-stone-300 px-2 py-1"
              />
              <button
                name="action"
                value="edit"
                disabled={pending}
                className="rounded-lg bg-emerald-700 px-3 py-1.5 font-medium text-white disabled:opacity-50"
              >
                {pending ? "Saving…" : "Refund this amount"}
              </button>
              <button type="button" onClick={() => setMode("buttons")} className="text-stone-500">
                Cancel
              </button>
            </div>
          )}
          {mode === "reject" && (
            <div className="flex flex-wrap items-center gap-2 text-sm">
              <input
                name="note"
                required
                autoFocus
                maxLength={500}
                placeholder="Why? The customer is told."
                className="min-w-56 flex-1 rounded-lg border border-stone-300 px-2 py-1"
              />
              <button
                name="action"
                value="reject"
                disabled={pending}
                className="rounded-lg bg-rose-700 px-3 py-1.5 font-medium text-white disabled:opacity-50"
              >
                {pending ? "Saving…" : "Reject"}
              </button>
              <button type="button" onClick={() => setMode("buttons")} className="text-stone-500">
                Cancel
              </button>
            </div>
          )}
          {state.error && (
            <p role="alert" className="rounded-lg bg-rose-50 px-2 py-1 text-xs text-rose-700">
              {state.error}
            </p>
          )}
        </form>
      ) : (
        <p className="mt-3 text-xs text-stone-500">Your role can view approvals but not decide them.</p>
      )}
    </article>
  );
}
