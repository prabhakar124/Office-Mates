/**
 * Knowledge Hub helpers shared by the documents list and detail pages. Pure (no React, no
 * browser globals) so they can be unit-tested.
 */

import { ApiError, type Schemas } from "@/lib/api/client";

export type DocumentType = Schemas["DocumentType"];
export type DocumentStatus = Schemas["DocumentStatus"];
export type DocumentSummary = Schemas["DocumentSummaryOut"];
export type DocumentDetail = Schemas["DocumentDetailOut"];
export type DocumentPage = Schemas["DocumentPage"];
export type VersionDetail = Schemas["VersionDetailOut"];
export type IngestionJob = Schemas["IngestionJobOut"];
export type Role = Schemas["Role"];
export type UploadLimits = Schemas["UploadLimitsOut"];

export const PAGE_SIZE = 25;
/** The API's largest page; polling refreshes at most this many listed documents at once. */
export const MAX_PAGE_SIZE = 100;
export const POLL_INTERVAL_MS = 3000;

export const DOCUMENT_TYPES: readonly { value: DocumentType; label: string }[] = [
  { value: "policy", label: "Policy" },
  { value: "handbook", label: "Handbook" },
  { value: "sop", label: "SOP" },
  { value: "report", label: "Report" },
  { value: "other", label: "Other" },
];

export function documentTypeLabel(value: DocumentType): string {
  return DOCUMENT_TYPES.find((t) => t.value === value)?.label ?? value;
}

/** Statuses a user can filter by (deleted documents are never listed). */
export const LISTED_STATUSES: readonly { value: DocumentStatus; label: string }[] = [
  { value: "ready", label: "Ready" },
  { value: "queued", label: "Queued" },
  { value: "processing", label: "Processing" },
  { value: "failed", label: "Failed" },
];

type BadgeVariant = "default" | "secondary" | "destructive" | "outline";

export function statusBadge(status: DocumentStatus): { label: string; variant: BadgeVariant } {
  switch (status) {
    case "ready":
      return { label: "Ready", variant: "default" };
    case "queued":
      return { label: "Queued", variant: "secondary" };
    case "processing":
      return { label: "Processing", variant: "secondary" };
    case "failed":
      return { label: "Failed", variant: "destructive" };
    case "deleted":
      return { label: "Deleted", variant: "outline" };
  }
}

/** Queued or processing: the page keeps polling until the job settles. */
export function isInProgress(status: DocumentStatus): boolean {
  return status === "queued" || status === "processing";
}

/** Owners, admins and editors change documents; members and viewers only read them. */
export function canManageDocuments(role: Role): boolean {
  return role === "owner" || role === "admin" || role === "editor";
}

/** File types the upload endpoint accepts (it checks the content too, not just the name). */
export const ACCEPTED_EXTENSIONS = [".pdf", ".docx", ".md", ".markdown", ".txt"] as const;
export const ACCEPT_ATTRIBUTE = [
  ...ACCEPTED_EXTENSIONS,
  "application/pdf",
  "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
  "text/markdown",
  "text/plain",
].join(",");

/**
 * Why a picked file cannot be uploaded, or null if it can. Checked before sending because
 * the API refuses an oversized body from its Content-Length and drops the connection, which
 * the browser could only report as a network error.
 */
export function fileProblem(
  file: { name: string; size: number },
  limits: UploadLimits | null,
): string | null {
  const accepted: readonly string[] = limits ? limits.extensions : ACCEPTED_EXTENSIONS;
  const lower = file.name.toLowerCase();
  if (!accepted.some((ext) => lower.endsWith(ext))) {
    return "Choose a PDF, Word (.docx), Markdown (.md) or text (.txt) file.";
  }
  if (file.size === 0) return "That file is empty.";
  if (limits && file.size > limits.max_upload_bytes) {
    return `That file is ${formatBytes(file.size)}; the limit is ${formatBytes(limits.max_upload_bytes)}.`;
  }
  return null;
}

export interface ListFilters {
  q?: string;
  docType?: DocumentType | "";
  status?: DocumentStatus | "";
}

/** Query string for GET /documents; empty filters are left out. */
export function documentsQuery(
  filters: ListFilters,
  { cursor, limit = PAGE_SIZE }: { cursor?: string | null; limit?: number } = {},
): string {
  const params = new URLSearchParams();
  const q = filters.q?.trim();
  if (q) params.set("q", q);
  if (filters.docType) params.set("doc_type", filters.docType);
  if (filters.status) params.set("status", filters.status);
  if (cursor) params.set("cursor", cursor);
  params.set("limit", String(Math.min(Math.max(1, limit), MAX_PAGE_SIZE)));
  return params.toString();
}

const DOCUMENT_TYPE_VALUES = new Set<string>(DOCUMENT_TYPES.map((t) => t.value));
const STATUS_VALUES = new Set<string>(LISTED_STATUSES.map((s) => s.value));

/** Filters from the page URL (/knowledge?q=…&type=…&status=…); unknown values are ignored. */
export function filtersFromSearch(search: Pick<URLSearchParams, "get">): Required<ListFilters> {
  const type = search.get("type") ?? "";
  const status = search.get("status") ?? "";
  return {
    q: search.get("q") ?? "",
    docType: DOCUMENT_TYPE_VALUES.has(type) ? (type as DocumentType) : "",
    status: STATUS_VALUES.has(status) ? (status as DocumentStatus) : "",
  };
}

/** The page URL's query string for these filters (empty ones left out). */
export function searchFromFilters(filters: ListFilters): string {
  const params = new URLSearchParams();
  const q = filters.q?.trim();
  if (q) params.set("q", q);
  if (filters.docType) params.set("type", filters.docType);
  if (filters.status) params.set("status", filters.status);
  return params.toString();
}

/**
 * A poll refreshed the first `fresh.items.length` documents; keep any further ones the user
 * had already loaded, without repeating a document that moved into the refreshed part.
 */
export function mergeRefreshedPage(
  current: DocumentPage,
  fresh: DocumentPage,
  requested: number,
): DocumentPage {
  if (current.items.length <= requested) return fresh;
  const seen = new Set(fresh.items.map((d) => d.id));
  const rest = current.items.slice(requested).filter((d) => !seen.has(d.id));
  return { items: [...fresh.items, ...rest], next_cursor: current.next_cursor };
}

export function formatBytes(bytes: number): string {
  if (bytes < 1024) return `${bytes} B`;
  const units = ["KB", "MB", "GB"];
  let value = bytes / 1024;
  let unit = 0;
  while (value >= 1024 && unit < units.length - 1) {
    value /= 1024;
    unit += 1;
  }
  return `${value >= 10 ? Math.round(value) : value.toFixed(1)} ${units[unit]}`;
}

const DATE_TIME = new Intl.DateTimeFormat(undefined, { dateStyle: "medium", timeStyle: "short" });
const DATE_ONLY = new Intl.DateTimeFormat(undefined, { dateStyle: "medium", timeZone: "UTC" });

export function formatDateTime(iso: string): string {
  return DATE_TIME.format(new Date(iso));
}

/** A calendar date (YYYY-MM-DD) as written, not shifted by the viewer's time zone. */
export function formatDate(isoDate: string): string {
  return DATE_ONLY.format(new Date(`${isoDate}T00:00:00Z`));
}

/** Where the stored original of a document (its newest version by default) is served. */
export function downloadPath(documentId: string, versionNo?: number): string {
  const base = `/api/v1/documents/${encodeURIComponent(documentId)}/download`;
  return versionNo === undefined ? base : `${base}?version=${versionNo}`;
}

const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;

export function isUuid(value: string): boolean {
  return UUID.test(value);
}

/** The last path segment of a problem's type URI, e.g. "duplicate-document". */
export function problemCode(err: unknown): string | undefined {
  if (!(err instanceof ApiError) || !err.problem?.type) return undefined;
  return err.problem.type.split("/").pop() || undefined;
}

/** What to tell the user when an upload is refused. The API's own wording where it has one. */
export function uploadErrorMessage(err: unknown): string {
  if (!(err instanceof ApiError)) return "The upload failed. Please try again.";
  if (err.unreachable) return "The server could not be reached. Check your connection and retry.";
  const { status, problem } = err;
  const explained = [problem?.title, problem?.detail].filter(Boolean).join(". ");
  switch (status) {
    case 401:
      return "Your session has expired. Sign in again, then retry the upload.";
    case 403:
      return "Your role cannot upload documents. Ask an editor or admin.";
    case 404:
      return "This document no longer exists.";
    case 409:
    case 413:
    case 415:
    case 422:
      return explained || "The file was rejected.";
    case 429:
      return "Too many uploads at once. Wait a moment and try again.";
    default:
      return "The upload failed. Please try again.";
  }
}

/** A short, user-safe message for any other failed Knowledge Hub request. */
export function requestErrorMessage(err: unknown, action: string): string {
  if (!(err instanceof ApiError)) return `Could not ${action}. Please try again.`;
  if (err.unreachable) return "The server could not be reached. Please try again shortly.";
  if (err.status === 403) return `Your role cannot ${action}.`;
  if (err.status === 404) return "This document no longer exists.";
  if (err.status === 409 || err.status === 422) {
    return err.problem?.detail ?? err.problem?.title ?? `Could not ${action}.`;
  }
  return `Could not ${action}. Please try again.`;
}

/** The version search serves: the newest one marked indexed, if any. */
export function searchableVersion(versions: readonly VersionDetail[]): VersionDetail | undefined {
  return versions
    .filter((v) => v.indexed_at !== null)
    .reduce<VersionDetail | undefined>(
      (best, v) => (best === undefined || v.version_no > best.version_no ? v : best),
      undefined,
    );
}
