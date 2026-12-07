// Small formatters shared by the dashboard's server and client components.

/** Millionths of a dollar as dollars: "$0.0042"; tiny amounts keep their first digits. */
export function usd(micro: number): string {
  const dollars = micro / 1_000_000;
  if (dollars === 0) return "$0";
  if (dollars >= 0.01) return `$${dollars.toFixed(3)}`;
  return `$${dollars.toPrecision(2)}`;
}

export function duration(seconds: number): string {
  if (seconds <= 0) return "—";
  if (seconds < 1) return `${Math.round(seconds * 1000)} ms`;
  if (seconds < 60) return `${seconds.toFixed(1)} s`;
  return `${Math.floor(seconds / 60)} min ${Math.round(seconds % 60)} s`;
}

export function tokens(n: number): string {
  return n >= 1000 ? `${(n / 1000).toFixed(1)}k` : String(n);
}

/** "3 min ago", "2 h ago", or a date for older ones. */
export function ago(iso: string, now: number = Date.now()): string {
  const seconds = Math.max(0, (now - new Date(iso).getTime()) / 1000);
  if (seconds < 60) return "just now";
  if (seconds < 3600) return `${Math.floor(seconds / 60)} min ago`;
  if (seconds < 86400) return `${Math.floor(seconds / 3600)} h ago`;
  return new Date(iso).toLocaleDateString("en-IN", { dateStyle: "medium" });
}

export const STATUS_LABELS: Record<string, string> = {
  ai_handling: "AI handling",
  needs_approval: "Needs approval",
  human_handling: "With a person",
  resolved: "Resolved",
};

export const STATUS_STYLES: Record<string, string> = {
  ai_handling: "bg-sky-50 text-sky-700 ring-sky-200",
  needs_approval: "bg-amber-50 text-amber-800 ring-amber-200",
  human_handling: "bg-violet-50 text-violet-700 ring-violet-200",
  resolved: "bg-stone-100 text-stone-600 ring-stone-200",
};
