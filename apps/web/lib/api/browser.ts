/**
 * API client for code running in the browser.
 *
 * Requests go to this origin's /api/v1/*, which Next.js (locally) or Caddy (deployed) forwards
 * to FastAPI, so the HttpOnly session cookies stay first-party. State-changing requests echo
 * the readable `om_csrf` cookie in the X-CSRF-Token header (double-submit, BLUEPRINT D10).
 * When the 15-minute access token has expired, one refresh is attempted and the request
 * retried; concurrent requests share that single refresh.
 */

import { ApiError, type ProblemDetail } from "./client";

export const API_PREFIX = "/api/v1";
export const CSRF_COOKIE = "om_csrf";
export const CSRF_HEADER = "X-CSRF-Token";

/** Auth endpoints never trigger a refresh-and-retry (that would loop or hide bad credentials). */
const NO_REFRESH_PATHS = new Set([
  "/auth/login",
  "/auth/refresh",
  "/auth/logout",
  "/auth/register",
]);

export interface BrowserApiDeps {
  fetchImpl: typeof fetch;
  /** Current value of document.cookie. */
  readCookies: () => string;
}

export function readCookie(cookieHeader: string, name: string): string | undefined {
  for (const part of cookieHeader.split(";")) {
    const [key, ...rest] = part.trim().split("=");
    if (key === name) return decodeURIComponent(rest.join("="));
  }
  return undefined;
}

export interface ApiRequest {
  method?: "GET" | "POST" | "PUT" | "PATCH" | "DELETE";
  body?: unknown;
}

export function createBrowserApi(deps: BrowserApiDeps) {
  let refreshing: Promise<boolean> | null = null;

  async function send(path: string, { method = "GET", body }: ApiRequest): Promise<Response> {
    const headers: Record<string, string> = { Accept: "application/json" };
    if (body !== undefined) headers["Content-Type"] = "application/json";
    if (method !== "GET") {
      const csrf = readCookie(deps.readCookies(), CSRF_COOKIE);
      if (csrf) headers[CSRF_HEADER] = csrf;
    }
    try {
      return await deps.fetchImpl(`${API_PREFIX}${path}`, {
        method,
        headers,
        body: body === undefined ? undefined : JSON.stringify(body),
        credentials: "same-origin",
        cache: "no-store",
      });
    } catch (err) {
      throw new ApiError(`Request to ${path} failed`, null, undefined, { cause: err });
    }
  }

  /** Renew the session once (shared by concurrent callers); true if it worked. */
  function refresh(): Promise<boolean> {
    refreshing ??= send("/auth/refresh", { method: "POST" })
      .then((r) => r.ok)
      .catch(() => false)
      .finally(() => {
        refreshing = null;
      });
    return refreshing;
  }

  async function request<T>(path: string, options: ApiRequest = {}): Promise<T> {
    let response = await send(path, options);
    if (response.status === 401 && !NO_REFRESH_PATHS.has(path) && (await refresh())) {
      response = await send(path, options);
    }
    if (response.ok) {
      return (response.status === 204 ? undefined : await response.json()) as T;
    }
    let problem: ProblemDetail | undefined;
    try {
      problem = (await response.json()) as ProblemDetail;
    } catch {
      problem = undefined;
    }
    throw new ApiError(
      problem?.detail ?? problem?.title ?? `Request to ${path} failed`,
      response.status,
      problem,
    );
  }

  return { request, refresh };
}

let shared: ReturnType<typeof createBrowserApi> | null = null;

/** The app-wide client (one shared refresh across every component). */
export function browserApi(): ReturnType<typeof createBrowserApi> {
  shared ??= createBrowserApi({
    fetchImpl: (...args) => fetch(...args),
    readCookies: () => document.cookie,
  });
  return shared;
}
