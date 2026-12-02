import { describe, expect, it, vi } from "vitest";

import { ApiError } from "./client";
import { isAbortError, uploadForm, type UploadDeps } from "./upload";

type Reply = { status: number; body: string } | "network-error";

/** Stands in for XMLHttpRequest: replies as scripted, after reporting some progress. */
class FakeXhr {
  method = "";
  url = "";
  headers: Record<string, string> = {};
  sent: FormData | null = null;
  status = 0;
  responseText = "";
  upload: { onprogress: ((e: Partial<ProgressEvent>) => void) | null } = { onprogress: null };
  onload: (() => void) | null = null;
  onerror: (() => void) | null = null;
  onabort: (() => void) | null = null;
  aborted = false;

  constructor(private readonly reply: Reply | "hang") {}

  open(method: string, url: string) {
    this.method = method;
    this.url = url;
  }
  setRequestHeader(name: string, value: string) {
    this.headers[name] = value;
  }
  abort() {
    this.aborted = true;
    queueMicrotask(() => this.onabort?.());
  }
  send(body: FormData) {
    this.sent = body;
    if (this.reply === "hang") return;
    const reply = this.reply;
    queueMicrotask(() => {
      this.upload.onprogress?.({ lengthComputable: true, loaded: 50, total: 100 });
      this.upload.onprogress?.({ lengthComputable: true, loaded: 100, total: 100 });
      if (reply === "network-error") {
        this.onerror?.();
        return;
      }
      this.status = reply.status;
      this.responseText = reply.body;
      this.onload?.();
    });
  }
}

function deps(replies: Array<Reply | "hang">, refreshes: boolean[] = []) {
  const made: FakeXhr[] = [];
  const refresh = vi.fn(async () => refreshes.shift() ?? false);
  const value: UploadDeps = {
    createXhr: () => {
      const reply = replies.shift();
      if (reply === undefined) throw new Error("unexpected upload");
      const xhr = new FakeXhr(reply);
      made.push(xhr);
      return xhr as unknown as XMLHttpRequest;
    },
    readCookies: () => "om_csrf=tok%3D1",
    refresh,
  };
  return { deps: value, made, refresh };
}

const ok = { status: 202, body: JSON.stringify({ document: { id: "d1" } }) };
const unauthorized = { status: 401, body: JSON.stringify({ title: "Sign in required" }) };

function form(): FormData {
  const data = new FormData();
  data.set("file", new Blob(["hello"]), "notes.txt");
  return data;
}

describe("uploadForm", () => {
  it("posts the form with the CSRF header and reports progress", async () => {
    const { deps: d, made } = deps([ok]);
    const progress: number[] = [];
    const body = form();

    const result = await uploadForm<{ document: { id: string } }>(
      "/documents",
      body,
      { onProgress: (f) => progress.push(f) },
      d,
    );

    expect(result.document.id).toBe("d1");
    const [xhr] = made;
    expect([xhr.method, xhr.url]).toEqual(["POST", "/api/v1/documents"]);
    expect(xhr.headers["X-CSRF-Token"]).toBe("tok=1");
    expect(xhr.sent).toBe(body);
    expect(progress).toEqual([0.5, 1]);
  });

  it("refreshes an expired session once and sends the file again", async () => {
    const { deps: d, made, refresh } = deps([unauthorized, ok], [true]);
    const progress: number[] = [];

    await uploadForm("/documents", form(), { onProgress: (f) => progress.push(f) }, d);

    expect(refresh).toHaveBeenCalledTimes(1);
    expect(made).toHaveLength(2);
    expect(progress).toEqual([0.5, 1, 0, 0.5, 1]);
  });

  it("gives up when the session cannot be refreshed", async () => {
    const { deps: d, made } = deps([unauthorized], [false]);

    const err = await uploadForm("/documents", form(), {}, d).catch((e: unknown) => e);

    expect(err).toBeInstanceOf(ApiError);
    expect((err as ApiError).status).toBe(401);
    expect(made).toHaveLength(1);
  });

  it("raises the API's problem details", async () => {
    const problem = {
      type: "https://officemates.dev/problems/duplicate-document",
      title: "This file is already in the Knowledge Hub",
      status: 409,
      detail: "It was uploaded as Leave policy.",
    };
    const { deps: d } = deps([{ status: 409, body: JSON.stringify(problem) }]);

    const err = (await uploadForm("/documents", form(), {}, d).catch(
      (e: unknown) => e,
    )) as ApiError;

    expect(err.status).toBe(409);
    expect(err.problem).toEqual(problem);
    expect(err.message).toBe("It was uploaded as Leave policy.");
  });

  it("copes with a non-JSON error body", async () => {
    const { deps: d } = deps([{ status: 502, body: "<html>Bad gateway</html>" }]);

    const err = (await uploadForm("/documents", form(), {}, d).catch(
      (e: unknown) => e,
    )) as ApiError;

    expect([err.status, err.problem]).toEqual([502, undefined]);
  });

  it("reports a network failure as unreachable", async () => {
    const { deps: d } = deps(["network-error"]);

    const err = (await uploadForm("/documents", form(), {}, d).catch(
      (e: unknown) => e,
    )) as ApiError;

    expect(err.unreachable).toBe(true);
  });

  it("can be cancelled", async () => {
    const { deps: d, made } = deps(["hang"]);
    const controller = new AbortController();

    const pending = uploadForm("/documents", form(), { signal: controller.signal }, d);
    controller.abort();
    const err = await pending.catch((e: unknown) => e);

    expect(isAbortError(err)).toBe(true);
    expect(made[0].aborted).toBe(true);
  });

  it("does not start when already cancelled", async () => {
    const { deps: d, made } = deps([]);
    const controller = new AbortController();
    controller.abort();

    const err = await uploadForm("/documents", form(), { signal: controller.signal }, d).catch(
      (e: unknown) => e,
    );

    expect(isAbortError(err)).toBe(true);
    expect(made).toHaveLength(0);
  });
});
