import { Suspense } from "react";

import { LoginForm } from "./login-form";

// Staff login (Step 7.2). The frame is static; the form needs the URL's `next` and
// `expired`, which are per request, so it sits inside <Suspense> (Cache Components).

export default function LoginPage({ searchParams }: PageProps<"/login">) {
  return (
    <main className="flex flex-1 items-center justify-center px-6 py-16">
      <div className="w-full max-w-sm rounded-2xl border border-stone-200 bg-white p-8 shadow-sm">
        <h1 className="text-xl font-bold tracking-tight">Support dashboard</h1>
        <p className="mb-6 mt-1 text-sm text-stone-500">Log in with your staff account.</p>
        <Suspense>
          <Form searchParams={searchParams} />
        </Suspense>
      </div>
    </main>
  );
}

async function Form({ searchParams }: { searchParams: PageProps<"/login">["searchParams"] }) {
  const params = await searchParams;
  const next = typeof params.next === "string" ? params.next : "/dashboard";
  return <LoginForm next={next} expired={params.expired === "1"} />;
}
