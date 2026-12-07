"use client";

// Keeps a server-rendered page current (Step 7.2): listens to an SSE stream and, when one
// of `events` arrives, asks Next.js to render the page again on the server
// (router.refresh()). The page's data stays in one place, the api; the stream only says
// "something changed". Bursts (a run publishes several events in a second) are merged.

import { useRouter } from "next/navigation";
import { useEffect, useRef, useState } from "react";

type Props = { url: string; events: string[]; debounceMs?: number };

export function LiveRefresh({ url, events, debounceMs = 400 }: Props) {
  const router = useRouter();
  const [connected, setConnected] = useState(false);
  const timer = useRef<ReturnType<typeof setTimeout> | null>(null);
  const eventKey = events.join(",");

  useEffect(() => {
    const source = new EventSource(url);
    const refresh = () => {
      if (timer.current) clearTimeout(timer.current);
      timer.current = setTimeout(() => router.refresh(), debounceMs);
    };
    for (const name of eventKey.split(",")) source.addEventListener(name, refresh);
    source.onopen = () => setConnected(true);
    source.onerror = () => {
      setConnected(false);
      // A 401 from our route (the token expired) closes the stream for good: refreshing
      // the page lets its server side send the user back to the login page.
      if (source.readyState === EventSource.CLOSED) router.refresh();
    };
    return () => {
      source.close();
      if (timer.current) clearTimeout(timer.current);
    };
  }, [url, eventKey, debounceMs, router]);

  return (
    <span className="inline-flex items-center gap-1.5 text-xs text-stone-500" aria-live="polite">
      <span className={`h-2 w-2 rounded-full ${connected ? "bg-emerald-500" : "bg-stone-300"}`} />
      {connected ? "Live" : "Connecting…"}
    </span>
  );
}
