import { type NextRequest, NextResponse } from "next/server";

// The optimistic check (Step 7.2): no staff cookie, no dashboard. It only looks for the
// cookie, quickly, on every matching request; the real check is support-api's, on every
// data call (an expired or forged token gets a 401 there and a trip back to /login).

export function proxy(request: NextRequest) {
  if (!request.cookies.has("staff_session")) {
    const login = new URL("/login", request.url);
    login.searchParams.set("next", request.nextUrl.pathname + request.nextUrl.search);
    return NextResponse.redirect(login);
  }
  return NextResponse.next();
}

export const config = {
  matcher: ["/dashboard/:path*"],
};
