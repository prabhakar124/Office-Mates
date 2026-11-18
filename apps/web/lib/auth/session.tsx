"use client";

import { usePathname, useRouter } from "next/navigation";
import { createContext, use, useCallback, useEffect, useState } from "react";

import { ApiError, type Schemas } from "@/lib/api/client";
import { browserApi } from "@/lib/api/browser";
import { LOGIN_PATH, loginUrl } from "@/lib/auth/routes";

export type Me = Schemas["MeResponse"];

type SessionState =
  { status: "loading" } | { status: "ready"; me: Me } | { status: "error"; message: string };

interface SessionValue {
  me: Me;
  logout: () => Promise<void>;
}

const SessionContext = createContext<SessionValue | null>(null);

/** The signed-in user, or null while the session is still loading. */
export function useOptionalSession(): SessionValue | null {
  return use(SessionContext);
}

/** The signed-in user. Only for components rendered after the session has loaded. */
export function useSession(): SessionValue {
  const value = use(SessionContext);
  if (!value) throw new Error("useSession must be used once the session has loaded");
  return value;
}

/**
 * Loads the current user from /me (refreshing the session if the access token expired)
 * and renders its children only once signed in. No session: off to the login page.
 */
export function SessionGate({
  children,
  fallback,
}: {
  children: React.ReactNode;
  fallback: React.ReactNode;
}) {
  const router = useRouter();
  const pathname = usePathname();
  const [state, setState] = useState<SessionState>({ status: "loading" });

  useEffect(() => {
    let cancelled = false;
    browserApi()
      .request<Me>("/me")
      .then((me) => {
        if (!cancelled) setState({ status: "ready", me });
      })
      .catch((err: unknown) => {
        if (cancelled) return;
        if (err instanceof ApiError && err.status === 401) {
          router.replace(loginUrl(pathname + window.location.search));
          return;
        }
        const message =
          err instanceof ApiError && err.unreachable
            ? "The API server could not be reached."
            : "Your session could not be loaded.";
        setState({ status: "error", message });
      });
    return () => {
      cancelled = true;
    };
    // Load once per mount; navigating inside the shell keeps the same session.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  const logout = useCallback(async () => {
    try {
      await browserApi().request<void>("/auth/logout", { method: "POST" });
    } finally {
      router.replace(LOGIN_PATH);
      router.refresh();
    }
  }, [router]);

  if (state.status === "ready") {
    return <SessionContext value={{ me: state.me, logout }}>{children}</SessionContext>;
  }
  // Until the session is confirmed the page stays in the tree but hidden, so Next.js can still
  // prerender and validate it; components that need the user use useOptionalSession().
  return (
    <>
      {state.status === "loading" ? (
        fallback
      ) : (
        <div className="flex min-h-svh items-center justify-center p-6">
          <p className="text-muted-foreground text-sm" role="alert">
            {state.message} Reload the page to try again.
          </p>
        </div>
      )}
      <div hidden>{children}</div>
    </>
  );
}
