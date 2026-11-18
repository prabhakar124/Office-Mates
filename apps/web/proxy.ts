import { NextResponse, type NextRequest } from "next/server";

import { isPublicPath, loginUrl, SESSION_HINT_COOKIES } from "@/lib/auth/routes";

/**
 * Optimistic check only: with no session cookies at all, go straight to the login page
 * instead of rendering the app shell first. The real check is the API itself, which rejects
 * every request without a valid session; the shell then sends the user to /login.
 */
export function proxy(request: NextRequest) {
  const { pathname, search } = request.nextUrl;
  if (isPublicPath(pathname)) return NextResponse.next();
  if (SESSION_HINT_COOKIES.some((name) => request.cookies.has(name))) return NextResponse.next();
  return NextResponse.redirect(new URL(loginUrl(pathname + search), request.url));
}

export const config = {
  // Pages only: not the API (it answers 401 itself), Next.js assets or files with extensions.
  matcher: ["/((?!api/|_next/static|_next/image|.*\\.[\\w]+$).*)"],
};
