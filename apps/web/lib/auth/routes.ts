/** Which pages need a session, and where to send people afterwards. Pure: unit-tested. */

export const LOGIN_PATH = "/login";

/** Cookies whose presence means "probably signed in" on page requests. The refresh cookie is
 * scoped to /api/v1/auth, so pages never see it; the CSRF cookie lives as long as it does. */
export const SESSION_HINT_COOKIES = ["om_access", "om_csrf"] as const;

export function isPublicPath(pathname: string): boolean {
  return pathname === LOGIN_PATH || pathname.startsWith(`${LOGIN_PATH}/`);
}

/** Only same-site paths, so ?next= can't send someone to another website after login. */
export function safeNextPath(next: string | null | undefined): string {
  if (!next || !next.startsWith("/") || next.startsWith("//") || next.startsWith("/\\")) {
    return "/";
  }
  return isPublicPath(next.split("?")[0]) ? "/" : next;
}

export function loginUrl(currentPath: string): string {
  const next = safeNextPath(currentPath);
  return next === "/" ? LOGIN_PATH : `${LOGIN_PATH}?next=${encodeURIComponent(next)}`;
}
