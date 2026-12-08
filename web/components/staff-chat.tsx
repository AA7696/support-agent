"use client";

// A conversation as staff see it, and what they can do with it (Step 7.3, D-043).
//
// - Take over / hand back / resolve wait for the server: someone else may hold the
//   conversation, and the page should never claim "yours" when it isn't.
// - A staff reply is optimistic: it shows at once, greyed, while it is sent. When the
//   action finishes, the page re-renders with the saved message and the optimistic one is
//   dropped; if sending failed, it is simply gone, and the text is back in the box.

import { useOptimistic, useRef, useState, useTransition } from "react";

import { type ActionResult, handBack, resolve, sendReply, takeOver } from "@/app/dashboard/actions";
import { ago } from "@/lib/format";
import type { ConversationDetail, StaffMessage } from "@/lib/staff";

type Props = { conversation: ConversationDetail; meId: string; canAct: boolean };

type Shown = StaffMessage & { sending?: boolean };

export function StaffChat({ conversation, meId, canAct }: Props) {
  const [error, setError] = useState<string | null>(null);
  const [changing, startChange] = useTransition();
  const [draft, setDraft] = useState("");
  const [messages, addSending] = useOptimistic<Shown[], Shown>(conversation.messages, (list, m) => [
    ...list,
    m,
  ]);
  const [, startSend] = useTransition();
  const form = useRef<HTMLFormElement>(null);

  const owner = conversation.assigned_user;
  const mine = owner?.id === meId && conversation.status === "human_handling";
  const someoneElse = owner !== null && owner.id !== meId;

  const run = (action: (id: string) => Promise<ActionResult>) =>
    startChange(async () => {
      setError(null);
      const result = await action(conversation.id);
      if (result.error) setError(result.error);
    });

  const send = (content: string) => {
    const text = content.trim();
    if (!text) return;
    setError(null);
    setDraft("");
    startSend(async () => {
      addSending({
        id: `sending-${Date.now()}`,
        sender: "staff",
        author: { id: meId, name: "You" },
        content: text,
        created_at: new Date().toISOString(),
        flag_reason: null,
        sending: true,
      });
      const result = await sendReply(conversation.id, text);
      if (result.error) {
        setError(result.error);
        setDraft(text); // the optimistic bubble disappears; the words don't
      }
    });
  };

  return (
    <div className="space-y-3">
      {canAct && (
        <div className="flex flex-wrap items-center gap-2 rounded-xl border border-stone-200 bg-white px-3 py-2 text-sm">
          <span className="mr-auto text-stone-600">{ownerLine(conversation, meId)}</span>
          {conversation.status === "needs_approval" && (
            <span className="text-xs text-amber-800">Decide the approval below to carry on.</span>
          )}
          {!someoneElse && !mine && (conversation.status === "ai_handling" || conversation.status === "human_handling") && (
            <Button onClick={() => run(takeOver)} disabled={changing} primary>
              Take over
            </Button>
          )}
          {!someoneElse && conversation.status === "human_handling" && (
            <Button onClick={() => run(handBack)} disabled={changing}>
              Hand back to AI
            </Button>
          )}
          {!someoneElse && (conversation.status === "ai_handling" || conversation.status === "human_handling") && (
            <Button onClick={() => run(resolve)} disabled={changing}>
              Resolve
            </Button>
          )}
        </div>
      )}
      {error && (
        <p role="alert" className="rounded-lg bg-rose-50 px-3 py-2 text-xs text-rose-700">
          {error}
        </p>
      )}

      <section aria-label="Messages" className="space-y-3">
        {messages.map((m) => (
          <Bubble key={m.id} message={m} />
        ))}
      </section>

      {canAct && mine && (
        <form
          ref={form}
          onSubmit={(e) => {
            e.preventDefault();
            send(draft);
          }}
          className="flex gap-2 pt-2"
        >
          <textarea
            value={draft}
            onChange={(e) => setDraft(e.target.value)}
            onKeyDown={(e) => {
              if (e.key === "Enter" && !e.shiftKey) {
                e.preventDefault();
                form.current?.requestSubmit();
              }
            }}
            rows={2}
            maxLength={4000}
            placeholder="Reply to the customer (Enter to send, Shift+Enter for a new line)"
            className="flex-1 resize-none rounded-lg border border-stone-300 px-3 py-2 text-sm outline-none focus:border-stone-600"
          />
          <button
            type="submit"
            disabled={!draft.trim()}
            className="self-end rounded-lg bg-stone-900 px-4 py-2 text-sm font-medium text-white disabled:opacity-40"
          >
            Send
          </button>
        </form>
      )}
    </div>
  );
}

function ownerLine(c: ConversationDetail, meId: string): string {
  if (c.status === "resolved") return "Resolved.";
  if (c.status === "needs_approval") return "Paused: an action needs approval.";
  if (c.status === "ai_handling") return "The AI is answering.";
  if (!c.assigned_user) return "Waiting for a person: nobody has taken it yet.";
  return c.assigned_user.id === meId ? "You are answering." : `${c.assigned_user.name} is answering.`;
}

function Button({
  children,
  onClick,
  disabled,
  primary = false,
}: {
  children: React.ReactNode;
  onClick: () => void;
  disabled: boolean;
  primary?: boolean;
}) {
  return (
    <button
      type="button"
      onClick={onClick}
      disabled={disabled}
      className={`rounded-lg px-3 py-1 disabled:opacity-50 ${
        primary ? "bg-stone-900 text-white hover:bg-stone-700" : "border border-stone-300 hover:bg-stone-100"
      }`}
    >
      {children}
    </button>
  );
}

const SENDER_LABELS: Record<StaffMessage["sender"], string> = {
  customer: "Customer",
  ai: "AI",
  staff: "Staff",
  system: "System",
};

function Bubble({ message }: { message: Shown }) {
  if (message.sender === "system") {
    return <p className="text-center text-xs text-stone-500">{message.content}</p>;
  }
  const customer = message.sender === "customer";
  const label = message.sender === "staff" && message.author ? message.author.name : SENDER_LABELS[message.sender];
  return (
    <div className={`flex flex-col ${customer ? "items-start" : "items-end"}`}>
      <span className="mb-0.5 text-[11px] text-stone-400">
        {label} · {message.sending ? "sending…" : ago(message.created_at)}
      </span>
      <p
        className={`max-w-[90%] whitespace-pre-wrap rounded-2xl px-3 py-2 text-sm ${
          customer
            ? "bg-white shadow-sm ring-1 ring-stone-200"
            : message.sender === "staff"
              ? "bg-violet-700 text-white"
              : "bg-stone-800 text-white"
        } ${message.sending ? "opacity-50" : ""}`}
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
