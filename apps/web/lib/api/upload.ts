/**
 * File uploads from the browser, with progress.
 *
 * fetch() cannot report upload progress, so this uses XMLHttpRequest, with the same rules as
 * the JSON client in `browser.ts`: same-origin /api/v1/*, the CSRF cookie echoed in a header,
 * and one session refresh followed by a retry when the access token has expired.
 */

import { API_PREFIX, CSRF_COOKIE, CSRF_HEADER, browserApi, readCookie } from "./browser";
import { ApiError, type ProblemDetail } from "./client";

export interface UploadDeps {
  createXhr: () => XMLHttpRequest;
  /** Current value of document.cookie. */
  readCookies: () => string;
  /** Renew the session; true if it worked. */
  refresh: () => Promise<boolean>;
}

export interface UploadOptions {
  /** Share of the body sent so far, from 0 to 1. */
  onProgress?: (fraction: number) => void;
  signal?: AbortSignal;
}

interface RawResponse {
  status: number;
  body: string;
}

export function isAbortError(err: unknown): boolean {
  return err instanceof Error && err.name === "AbortError";
}

function aborted(): Error {
  const err = new Error("The upload was cancelled.");
  err.name = "AbortError";
  return err;
}

function sendOnce(
  deps: UploadDeps,
  path: string,
  form: FormData,
  { onProgress, signal }: UploadOptions,
): Promise<RawResponse> {
  return new Promise((resolve, reject) => {
    if (signal?.aborted) {
      reject(aborted());
      return;
    }
    const xhr = deps.createXhr();
    const onAbort = () => xhr.abort();
    const done = () => signal?.removeEventListener("abort", onAbort);
    xhr.open("POST", `${API_PREFIX}${path}`);
    xhr.setRequestHeader("Accept", "application/json");
    const csrf = readCookie(deps.readCookies(), CSRF_COOKIE);
    if (csrf) xhr.setRequestHeader(CSRF_HEADER, csrf);
    xhr.upload.onprogress = (event) => {
      if (event.lengthComputable && event.total > 0) onProgress?.(event.loaded / event.total);
    };
    xhr.onload = () => {
      done();
      resolve({ status: xhr.status, body: xhr.responseText });
    };
    xhr.onerror = () => {
      done();
      reject(new ApiError(`Upload to ${path} failed`, null));
    };
    xhr.onabort = () => {
      done();
      reject(aborted());
    };
    signal?.addEventListener("abort", onAbort, { once: true });
    xhr.send(form);
  });
}

function parse(body: string): unknown {
  try {
    return JSON.parse(body) as unknown;
  } catch {
    return undefined;
  }
}

/** POST a multipart form to the API and return its JSON reply, or throw an ApiError. */
export async function uploadForm<T>(
  path: string,
  form: FormData,
  options: UploadOptions = {},
  deps: UploadDeps = defaultDeps(),
): Promise<T> {
  let response = await sendOnce(deps, path, form, options);
  if (response.status === 401 && (await deps.refresh())) {
    options.onProgress?.(0); // the whole file goes again
    response = await sendOnce(deps, path, form, options);
  }
  if (response.status >= 200 && response.status < 300) {
    return parse(response.body) as T;
  }
  const problem = parse(response.body) as ProblemDetail | undefined;
  throw new ApiError(
    problem?.detail ?? problem?.title ?? `Upload to ${path} failed`,
    response.status,
    problem,
  );
}

function defaultDeps(): UploadDeps {
  return {
    createXhr: () => new XMLHttpRequest(),
    readCookies: () => document.cookie,
    refresh: () => browserApi().refresh(),
  };
}
