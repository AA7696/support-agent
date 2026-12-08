// A run's trace as a collapsible tree with waterfall bars (Step 7.2, D-042). A server
// component: the tree is built here, and <details> opens and closes without any script.

import { duration, tokens, usd } from "@/lib/format";
import type { RunTrace, Span } from "@/lib/staff";

type Node = Span & { children: Node[] };

function buildTree(spans: Span[]): Node | null {
  const nodes = new Map<string, Node>(spans.map((s) => [s.id, { ...s, children: [] }]));
  let root: Node | null = null;
  for (const node of nodes.values()) {
    const parent = node.parent_id ? nodes.get(node.parent_id) : undefined;
    if (parent) parent.children.push(node);
    else if (!node.parent_id) root = node;
  }
  for (const node of nodes.values()) node.children.sort((a, b) => a.position - b.position);
  return root;
}

const KIND_STYLES: Record<Span["kind"], string> = {
  run: "bg-stone-800",
  layer: "bg-indigo-400",
  model: "bg-sky-500",
  tool: "bg-emerald-500",
};

const DECISION_STYLES: Record<string, string> = {
  allow: "bg-emerald-50 text-emerald-700 ring-emerald-200",
  deny: "bg-rose-50 text-rose-700 ring-rose-200",
  needs_approval: "bg-amber-50 text-amber-800 ring-amber-200",
};

export function RunTraceView({ run, index }: { run: RunTrace; index: number }) {
  const root = buildTree(run.spans);
  const runSeconds = root?.seconds ?? 0;
  return (
    <section className="overflow-hidden rounded-xl border border-stone-200 bg-white">
      <header className="flex flex-wrap items-baseline gap-x-4 gap-y-1 border-b border-stone-200 px-4 py-2 text-sm">
        <span className="font-medium">Run {index}</span>
        <span className="text-stone-500">{run.status.replace("_", " ")}</span>
        {run.resumes > 0 && <span className="text-stone-500">resumed {run.resumes}×</span>}
        <span className="ml-auto flex gap-4 tabular-nums text-stone-600">
          <span title="Wall-clock time of the traced work">{duration(runSeconds)}</span>
          <span title="Input / output tokens">
            {tokens(run.input_tokens)} in · {tokens(run.output_tokens)} out
          </span>
          <span className="font-medium text-stone-900">{usd(run.cost_micro_usd)}</span>
        </span>
      </header>
      {run.error && <p className="bg-rose-50 px-4 py-2 text-xs text-rose-700">{run.error}</p>}
      {run.unsent_reply && (
        <div className="border-b border-stone-200 bg-violet-50 px-4 py-2 text-xs text-violet-900">
          <p className="font-medium">Not sent: a staff member took over before this run finished.</p>
          <p className="mt-1 whitespace-pre-wrap text-violet-800">{run.unsent_reply}</p>
        </div>
      )}
      {root ? (
        <div className="py-1 text-xs">
          <ColumnHeads />
          {root.children.map((child) => (
            <TraceRow key={child.id} node={child} depth={0} root={root} />
          ))}
        </div>
      ) : (
        <p className="px-4 py-3 text-xs text-stone-500">
          No detailed trace recorded for this run (it ran before traces were saved, or hasn&apos;t
          finished yet).
        </p>
      )}
    </section>
  );
}

function ColumnHeads() {
  return (
    <div className="grid grid-cols-[minmax(0,1fr)_9rem_4rem_6rem_4.5rem] gap-2 px-4 pb-1 text-[11px] uppercase tracking-wide text-stone-400">
      <span>Step</span>
      <span>Timeline</span>
      <span className="text-right">Time</span>
      <span className="text-right">Tokens</span>
      <span className="text-right">Cost</span>
    </div>
  );
}

function TraceRow({ node, depth, root }: { node: Node; depth: number; root: Node }) {
  const hasBody = node.children.length > 0 || Object.keys(node.details).length > 0;
  const summary = (
    <div className="grid grid-cols-[minmax(0,1fr)_9rem_4rem_6rem_4.5rem] items-center gap-2 px-4 py-1 hover:bg-stone-50">
      <span className="flex min-w-0 items-center gap-1.5" style={{ paddingLeft: depth * 14 }}>
        <span className={`h-2 w-2 shrink-0 rounded-sm ${KIND_STYLES[node.kind]}`} />
        <span className={`truncate ${node.kind === "layer" ? "font-medium" : ""}`}>{node.name}</span>
        {node.kind === "tool" && <Decision details={node.details} />}
        {node.model && <span className="truncate text-stone-400">{node.model}</span>}
      </span>
      <Bar node={node} root={root} />
      <span className="text-right tabular-nums text-stone-600">{duration(node.seconds)}</span>
      <span className="text-right tabular-nums text-stone-600">
        {node.input_tokens || node.output_tokens
          ? `${tokens(node.input_tokens)} / ${tokens(node.output_tokens)}`
          : ""}
      </span>
      <span className="text-right tabular-nums text-stone-600">
        {node.cost_micro_usd ? usd(node.cost_micro_usd) : node.details.price_unknown ? "?" : ""}
      </span>
    </div>
  );
  if (!hasBody) return summary;
  return (
    <details open={node.kind === "layer"} className="group">
      <summary className="cursor-pointer list-none [&::-webkit-details-marker]:hidden">{summary}</summary>
      {Object.keys(node.details).length > 0 && <Details node={node} depth={depth} />}
      {node.children.map((child) => (
        <TraceRow key={child.id} node={child} depth={depth + 1} root={root} />
      ))}
    </details>
  );
}

function Bar({ node, root }: { node: Node; root: Node }) {
  if (!node.started_at || !root.started_at || root.seconds <= 0) {
    return <span className="h-2 rounded bg-stone-100" />;
  }
  const offset = (new Date(node.started_at).getTime() - new Date(root.started_at).getTime()) / 1000;
  const left = Math.min(100, Math.max(0, (offset / root.seconds) * 100));
  const width = Math.max(1, Math.min(100 - left, (node.seconds / root.seconds) * 100));
  return (
    <span className="relative h-2 rounded bg-stone-100" title={`starts at +${duration(offset)}`}>
      <span
        className={`absolute top-0 h-2 rounded ${KIND_STYLES[node.kind]}`}
        style={{ left: `${left}%`, width: `${width}%` }}
      />
    </span>
  );
}

function Decision({ details }: { details: Record<string, unknown> }) {
  const decision = typeof details.decision === "string" ? details.decision : "";
  if (!decision) return null;
  const rule = typeof details.rule === "string" ? details.rule : "";
  return (
    <span
      className={`shrink-0 rounded-full px-1.5 py-px text-[10px] ring-1 ${DECISION_STYLES[decision] ?? "bg-stone-100"}`}
      title={rule}
    >
      {decision.replace("_", " ")}
      {rule ? ` · ${rule}` : ""}
    </span>
  );
}

function Details({ node, depth }: { node: Node; depth: number }) {
  const shown = Object.fromEntries(
    Object.entries(node.details).filter(([key]) => key !== "price_unknown"),
  );
  if (Object.keys(shown).length === 0) return null;
  return (
    <pre
      className="mx-4 my-1 max-h-64 overflow-auto whitespace-pre-wrap rounded-lg bg-stone-50 p-2 font-mono text-[11px] leading-relaxed text-stone-700"
      style={{ marginLeft: 16 + depth * 14 + 14 }}
    >
      {JSON.stringify(shown, null, 2)}
    </pre>
  );
}
