import { describe, expect, it, vi } from "vitest";

import { createBrowserApi, readCookie } from "./browser";
import { ApiError } from "./client";

type Call = { url: string; init: RequestInit };

function fakeFetch(responses: Record<string, Array<() => Response>>) {
  const calls: Call[] = [];
  const fetchImpl = vi.fn(async (url: string | URL | Request, init?: RequestInit) => {
    const key = `${init?.method ?? "GET"} ${String(url)}`;
    calls.push({ url: key, init: init ?? {} });
    const next = responses[key]?.shift();
    if (!next) throw new Error(`unexpected request ${key}`);
    return next();
  });
  return { fetchImpl: fetchImpl as unknown as typeof fetch, calls };
}

const json =
  (body: unknown, status = 200) =>
  () =>
    new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json" } });
const empty = (status: number) => () => new Response(null, { status });
const unauthorized = json({ title: "Sign in required", status: 401 }, 401);

const cookies = () => "theme=dark; om_csrf=abc%3D123; other=1";

describe("readCookie", () => {
  it("finds and decodes a cookie", () => {
    expect(readCookie(cookies(), "om_csrf")).toBe("abc=123");
    expect(readCookie(cookies(), "missing")).toBeUndefined();
  });
});

describe("browser API client", () => {
  it("sends the CSRF header on state-changing requests only", async () => {
    const { fetchImpl, calls } = fakeFetch({
      "GET /api/v1/me": [json({ ok: true })],
      "POST /api/v1/auth/logout": [empty(204)],
    });
    const api = createBrowserApi({ fetchImpl, readCookies: cookies });

    await api.request("/me");
    await expect(api.request("/auth/logout", { method: "POST" })).resolves.toBeUndefined();

    const headers = calls.map((c) => c.init.headers as Record<string, string>);
    expect(headers[0]["X-CSRF-Token"]).toBeUndefined();
    expect(headers[1]["X-CSRF-Token"]).toBe("abc=123");
  });

  it("refreshes once on 401 and retries the request", async () => {
    const { fetchImpl, calls } = fakeFetch({
      "GET /api/v1/me": [unauthorized, json({ user: "me" })],
      "POST /api/v1/auth/refresh": [empty(204)],
    });
    const api = createBrowserApi({ fetchImpl, readCookies: cookies });

    await expect(api.request("/me")).resolves.toEqual({ user: "me" });
    expect(calls.map((c) => c.url)).toEqual([
      "GET /api/v1/me",
      "POST /api/v1/auth/refresh",
      "GET /api/v1/me",
    ]);
  });

  it("shares one refresh between concurrent requests", async () => {
    const { fetchImpl, calls } = fakeFetch({
      "GET /api/v1/me": [unauthorized, unauthorized, json(1), json(2)],
      "POST /api/v1/auth/refresh": [empty(204)],
    });
    const api = createBrowserApi({ fetchImpl, readCookies: cookies });

    await Promise.all([api.request("/me"), api.request("/me")]);
    expect(calls.filter((c) => c.url.includes("refresh"))).toHaveLength(1);
  });

  it("gives up with 401 when the refresh fails", async () => {
    const { fetchImpl } = fakeFetch({
      "GET /api/v1/me": [unauthorized],
      "POST /api/v1/auth/refresh": [unauthorized],
    });
    const api = createBrowserApi({ fetchImpl, readCookies: cookies });

    const err = (await api.request("/me").catch((e: unknown) => e)) as ApiError;
    expect(err).toBeInstanceOf(ApiError);
    expect(err.status).toBe(401);
  });

  it("never refreshes for a failed login", async () => {
    const { fetchImpl, calls } = fakeFetch({
      "POST /api/v1/auth/login": [unauthorized],
    });
    const api = createBrowserApi({ fetchImpl, readCookies: () => "" });

    await expect(
      api.request("/auth/login", { method: "POST", body: { email: "a@b.c", password: "x" } }),
    ).rejects.toMatchObject({ status: 401 });
    expect(calls).toHaveLength(1);
    expect(calls[0].init.body).toBe('{"email":"a@b.c","password":"x"}');
  });

  it("marks network failures as unreachable", async () => {
    const fetchImpl = vi.fn(async () => {
      throw new TypeError("fetch failed");
    }) as unknown as typeof fetch;
    const api = createBrowserApi({ fetchImpl, readCookies: cookies });

    await expect(api.request("/me")).rejects.toMatchObject({ unreachable: true });
  });
});
