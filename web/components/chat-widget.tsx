"use client";

// The chat widget (Step 7.1): a client component, because it keeps state, reacts to
// typing and holds a live connection. It talks only to this site's /api/chat routes; the
// server side adds the customer token (D-041).

import { useCallback, useEffect, useReducer, useRef, useState } from "react";

import {
  type Action,
  type ChatMessage,
  canSend,
  chatReducer,
  initialState,
  type RunStatus,
} from "@/lib/chat-state";

type Props = { email: string; firstName: string };

function storageKey(email: string): string {
  return `support-chat:${email}`; // one conversation per customer, per browser
}

export function ChatWidget({ email, firstName }: Props) {
  const [open, setOpen] = useState(false);
  const [state, dispatch] = useReducer(chatReducer, initialState);
  const [conversationId, setConversationId] = useState<string | null>(null);
  const [draft, setDraft] = useState("");
  const bottom = useRef<HTMLDivElement>(null);

  // On load: carry on with the conversation this browser was in, unless it's finished.
  useEffect(() => {
    const saved = localStorage.getItem(storageKey(email));
    if (!saved) {
      dispatch({ type: "loaded", messages: [], status: null });
      return;
    }
    let cancelled = false;
    fetch(`/api/chat/conversations/${saved}`)
      .then(async (r) => {
        if (cancelled) return;
        const body = r.ok ? await r.json() : null;
        if (!body || body.status === "resolved") {
          localStorage.removeItem(storageKey(email)); // gone, not theirs, or finished
          dispatch({ type: "loaded", messages: [], status: null });
          return;
        }
        dispatch({ type: "loaded", messages: body.messages as ChatMessage[], status: body.status });
        setConversationId(saved);
      })
      .catch(() => !cancelled && dispatch({ type: "loaded", messages: [], status: null }));
    return () => {
      cancelled = true;
    };
  }, [email]);

  // Live updates while there's a conversation. EventSource reconnects by itself and sends
  // Last-Event-ID, so nothing is missed or repeated.
  useEffect(() => {
    if (!conversationId) return;
    const source = new EventSource(`/api/chat/conversations/${conversationId}/events`);
    const on = (name: string, toAction: (data: Record<string, unknown>) => Action) =>
      source.addEventListener(name, (e) => dispatch(toAction(JSON.parse((e as MessageEvent).data))));
    on("run", (d) => ({ type: "run", status: d.status as RunStatus }));
    on("progress", (d) => ({ type: "progress", text: String(d.text) }));
    on("reply", (d) => ({ type: "reply", messageId: String(d.message_id), content: String(d.content) }));
    on("message", (d) => ({
      type: "message",
      status: String(d.status),
      message: {
        id: String(d.message_id),
        sender: d.sender === "staff" ? "staff" : "system",
        content: String(d.content),
        author: typeof d.author === "string" ? d.author : null,
      },
    }));
    source.onerror = () => dispatch({ type: "stream_lost" });
    return () => source.close();
  }, [conversationId]);

  useEffect(() => {
    bottom.current?.scrollIntoView({ behavior: "smooth" });
  }, [state.messages, state.progress, open]);

  const send = useCallback(async () => {
    const content = draft.trim();
    if (!content || !canSend(state.phase)) return;
    const localId = `local-${Date.now()}`;
    dispatch({ type: "sending", message: { id: localId, sender: "customer", content, pending: true } });
    setDraft("");
    try {
      const r = await fetch("/api/chat/messages", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ content, conversation_id: conversationId }),
      });
      const body = await r.json();
      if (!r.ok) throw new Error(body?.error?.message ?? "Your message couldn't be sent");
      localStorage.setItem(storageKey(email), body.conversation_id);
      setConversationId(body.conversation_id);
      dispatch({
        type: "accepted",
        localId,
        messageId: body.message_id,
        queued: body.agent_run_id !== null,
      });
    } catch (e) {
      dispatch({ type: "send_failed", localId, error: e instanceof Error ? e.message : String(e) });
      setDraft(content);
    }
  }, [draft, state.phase, conversationId, email]);

  const busy = state.phase === "sending" || state.phase === "queued" || state.phase === "working";

  if (!open) {
    return (
      <button
        onClick={() => setOpen(true)}
        className="fixed bottom-6 right-6 rounded-full bg-emerald-700 px-5 py-3 font-medium text-white shadow-lg hover:bg-emerald-800"
      >
        Chat with support
      </button>
    );
  }

  return (
    <section
      aria-label="Support chat"
      className="fixed bottom-6 right-6 flex h-[32rem] w-[22rem] flex-col overflow-hidden rounded-2xl border border-stone-200 bg-white shadow-2xl"
    >
      <header className="flex items-center justify-between bg-emerald-700 px-4 py-3 text-white">
        <div>
          <p className="font-semibold">Support</p>
          <p className="text-xs text-emerald-100">{statusLine(state.phase)}</p>
        </div>
        <button onClick={() => setOpen(false)} aria-label="Close chat" className="text-xl leading-none">
          ×
        </button>
      </header>

      <div className="flex-1 space-y-3 overflow-y-auto bg-stone-50 p-4 text-sm">
        {state.messages.length === 0 && state.phase !== "loading" && (
          <p className="text-stone-500">
            Hi {firstName}! Ask about an order, a delivery, a refund or a cancellation.
          </p>
        )}
        {state.messages.map((m) => (
          <Bubble key={m.id} message={m} />
        ))}
        {busy && (
          <div className="space-y-1 rounded-xl bg-white px-3 py-2 text-xs text-stone-500" aria-live="polite">
            {(state.progress.length ? state.progress : [state.phase === "working" ? "Working on it…" : "Sending…"]).map(
              (text, i, all) => (
                <p key={i} className={i === all.length - 1 ? "animate-pulse text-stone-700" : "line-through decoration-stone-300"}>
                  {text}
                </p>
              ),
            )}
          </div>
        )}
        {state.error && <p className="rounded-lg bg-amber-50 px-3 py-2 text-xs text-amber-800">{state.error}</p>}
        <div ref={bottom} />
      </div>

      <form
        onSubmit={(e) => {
          e.preventDefault();
          void send();
        }}
        className="flex gap-2 border-t border-stone-200 p-3"
      >
        <input
          value={draft}
          onChange={(e) => setDraft(e.target.value)}
          placeholder={busy ? "Please wait for the reply…" : "Type your message"}
          maxLength={4000}
          disabled={!canSend(state.phase)}
          className="flex-1 rounded-lg border border-stone-300 px-3 py-2 text-sm outline-none focus:border-emerald-600 disabled:bg-stone-100"
        />
        <button
          type="submit"
          disabled={!canSend(state.phase) || !draft.trim()}
          className="rounded-lg bg-emerald-700 px-3 py-2 text-sm font-medium text-white disabled:opacity-40"
        >
          Send
        </button>
      </form>
    </section>
  );
}

function Bubble({ message }: { message: ChatMessage }) {
  if (message.sender === "system") {
    return <p className="text-center text-xs text-stone-500">{message.content}</p>;
  }
  const mine = message.sender === "customer";
  return (
    <div className={`flex flex-col ${mine ? "items-end" : "items-start"}`}>
      {message.sender === "staff" && (
        <span className="mb-0.5 text-[11px] text-stone-500">{message.author ?? "Support"} · support team</span>
      )}
      <p
        className={`max-w-[85%] whitespace-pre-wrap rounded-2xl px-3 py-2 ${
          mine ? "bg-emerald-700 text-white" : "bg-white text-stone-800 shadow-sm"
        } ${message.pending ? "opacity-60" : ""}`}
      >
        {message.content}
      </p>
    </div>
  );
}

function statusLine(phase: string): string {
  switch (phase) {
    case "queued":
      return "Your message is in the queue…";
    case "working":
      return "Working on your request…";
    case "waiting":
      return "Waiting for a colleague's approval";
    case "with_person":
      return "A colleague will reply here";
    default:
      return "We usually reply within a minute";
  }
}
