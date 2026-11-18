"use client";

import { useRouter } from "next/navigation";
import { useState, useSyncExternalStore } from "react";

import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { ApiError } from "@/lib/api/client";
import { browserApi } from "@/lib/api/browser";
import { safeNextPath } from "@/lib/auth/routes";

export function loginErrorMessage(err: unknown): string {
  if (!(err instanceof ApiError)) return "Something went wrong. Please try again.";
  if (err.unreachable) return "The server could not be reached. Please try again shortly.";
  switch (err.status) {
    case 401:
      return "Email or password is incorrect.";
    case 403:
      return "Your account is not a member of an active organisation.";
    case 422:
      return "Enter a valid email address and your password.";
    case 429:
      return "Too many attempts. Wait a minute and try again.";
    default:
      return "Sign-in failed. Please try again.";
  }
}

const noopSubscribe = () => () => {};

/** False in the server HTML, true once React has hydrated in the browser. */
function useHydrated(): boolean {
  return useSyncExternalStore(
    noopSubscribe,
    () => true,
    () => false,
  );
}

export function LoginForm() {
  const router = useRouter();
  // Until React takes over, a submit would be a plain browser form post. Keep it disabled.
  const hydrated = useHydrated();
  const [error, setError] = useState<string | null>(null);
  const [pending, setPending] = useState(false);

  async function onSubmit(event: React.FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const form = new FormData(event.currentTarget);
    setPending(true);
    setError(null);
    try {
      await browserApi().request("/auth/login", {
        method: "POST",
        body: { email: String(form.get("email")), password: String(form.get("password")) },
      });
      const next = safeNextPath(new URLSearchParams(window.location.search).get("next"));
      router.replace(next);
      router.refresh();
    } catch (err) {
      setError(loginErrorMessage(err));
      setPending(false);
    }
  }

  return (
    // method="post": if a submit ever happens without JavaScript, credentials must not end
    // up in the URL (browser history, server logs).
    <form method="post" onSubmit={onSubmit} className="flex flex-col gap-4">
      <div className="flex flex-col gap-2">
        <label htmlFor="email" className="text-sm font-medium">
          Email
        </label>
        <Input id="email" name="email" type="email" autoComplete="username" required autoFocus />
      </div>
      <div className="flex flex-col gap-2">
        <label htmlFor="password" className="text-sm font-medium">
          Password
        </label>
        <Input
          id="password"
          name="password"
          type="password"
          autoComplete="current-password"
          required
        />
      </div>
      {error && (
        <p className="text-destructive text-sm" role="alert">
          {error}
        </p>
      )}
      <Button type="submit" disabled={pending || !hydrated} className="w-full">
        {pending ? "Signing in…" : "Sign in"}
      </Button>
    </form>
  );
}
