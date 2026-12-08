import Link from "next/link";
import { Suspense } from "react";

import { logOutStaff } from "@/app/login/actions";
import { getMe } from "@/lib/staff";

// The dashboard's frame (Step 7.2): a header with who is logged in. proxy.ts has already
// sent anyone without the staff cookie to /login; every page below checks for real.

export default function DashboardLayout({ children }: LayoutProps<"/dashboard">) {
  return (
    <div className="flex min-h-full flex-1 flex-col bg-stone-50">
      <header className="flex items-center justify-between border-b border-stone-200 bg-white px-6 py-3">
        <nav className="flex items-center gap-5">
          <Link href="/dashboard" className="font-semibold tracking-tight">
            Support dashboard
          </Link>
          <Link href="/dashboard" className="text-sm text-stone-600 hover:text-stone-900">
            Inbox
          </Link>
          <Link href="/dashboard/approvals" className="text-sm text-stone-600 hover:text-stone-900">
            Approvals
          </Link>
        </nav>
        <Suspense fallback={<span className="text-sm text-stone-400">…</span>}>
          <StaffMember />
        </Suspense>
      </header>
      <div className="flex flex-1 flex-col">{children}</div>
    </div>
  );
}

async function StaffMember() {
  const me = await getMe();
  return (
    <form action={logOutStaff} className="flex items-center gap-3 text-sm">
      <span>
        {me.name} <span className="text-stone-400">· {me.role}</span>
      </span>
      <button className="rounded-lg border border-stone-300 px-3 py-1 hover:bg-stone-100">Log out</button>
    </form>
  );
}
