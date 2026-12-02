import { describe, expect, it } from "vitest";

import { ApiError } from "@/lib/api/client";
import {
  canManageDocuments,
  documentsQuery,
  downloadPath,
  fileProblem,
  filtersFromSearch,
  formatBytes,
  formatDate,
  isInProgress,
  isUuid,
  mergeRefreshedPage,
  problemCode,
  requestErrorMessage,
  searchFromFilters,
  searchableVersion,
  statusBadge,
  uploadErrorMessage,
  type DocumentPage,
  type DocumentSummary,
  type VersionDetail,
} from "./knowledge";

function doc(id: string): DocumentSummary {
  return {
    id,
    title: id,
    doc_type: "policy",
    status: "ready",
    created_at: "2026-11-01T10:00:00Z",
    updated_at: "2026-11-01T10:00:00Z",
    latest_version: null,
    latest_job: null,
  };
}

function page(ids: string[], next_cursor: string | null = null): DocumentPage {
  return { items: ids.map(doc), next_cursor };
}

function version(version_no: number, indexed: boolean): VersionDetail {
  return {
    id: `v${version_no}`,
    version_no,
    original_filename: "policy.pdf",
    mime_type: "application/pdf",
    size_bytes: 10,
    sha256: "0".repeat(64),
    page_count: 1,
    effective_date: null,
    created_at: "2026-11-01T10:00:00Z",
    indexed_at: indexed ? "2026-11-01T10:01:00Z" : null,
    latest_job: null,
  } as VersionDetail;
}

const problem = (status: number, extra: Record<string, string> = {}) =>
  new ApiError("failed", status, {
    type: "https://officemates.dev/problems/duplicate-document",
    title: "This file is already in the Knowledge Hub",
    status,
    ...extra,
  });

describe("roles and statuses", () => {
  it("lets owners, admins and editors manage documents", () => {
    expect(["owner", "admin", "editor"].every((r) => canManageDocuments(r as never))).toBe(true);
    expect(["member", "viewer"].some((r) => canManageDocuments(r as never))).toBe(false);
  });

  it("polls only while a document is queued or processing", () => {
    expect(isInProgress("queued") && isInProgress("processing")).toBe(true);
    expect(isInProgress("ready") || isInProgress("failed")).toBe(false);
    expect(statusBadge("failed").variant).toBe("destructive");
  });
});

describe("list queries", () => {
  it("leaves out empty filters and caps the page size", () => {
    expect(documentsQuery({})).toBe("limit=25");
    expect(
      documentsQuery({ q: "  leave ", docType: "sop", status: "failed" }, { limit: 500 }),
    ).toBe("q=leave&doc_type=sop&status=failed&limit=100");
    expect(documentsQuery({ q: "" }, { cursor: "abc", limit: 0 })).toBe("cursor=abc&limit=1");
  });

  it("round-trips filters through the page URL, ignoring unknown values", () => {
    const search = searchFromFilters({ q: "travel & leave", docType: "handbook", status: "ready" });
    expect(filtersFromSearch(new URLSearchParams(search))).toEqual({
      q: "travel & leave",
      docType: "handbook",
      status: "ready",
    });
    expect(filtersFromSearch(new URLSearchParams("type=memo&status=deleted"))).toEqual({
      q: "",
      docType: "",
      status: "",
    });
    expect(searchFromFilters({ q: "  " })).toBe("");
  });
});

describe("mergeRefreshedPage", () => {
  it("takes the fresh page when nothing more was loaded", () => {
    const fresh = page(["new", "a"], "c2");
    expect(mergeRefreshedPage(page(["a"], "c1"), fresh, 25)).toBe(fresh);
  });

  it("keeps rows loaded beyond the refreshed ones, without duplicates", () => {
    const current = page(["a", "b", "c", "d"], "after-d");
    const fresh = page(["new", "a"], "after-a");

    const merged = mergeRefreshedPage(current, fresh, 2);

    expect(merged.items.map((d) => d.id)).toEqual(["new", "a", "c", "d"]);
    expect(merged.next_cursor).toBe("after-d");
  });
});

describe("formatting", () => {
  it("formats sizes", () => {
    expect(formatBytes(512)).toBe("512 B");
    expect(formatBytes(1536)).toBe("1.5 KB");
    expect(formatBytes(25 * 1024 * 1024)).toBe("25 MB");
  });

  it("shows a calendar date as written, whatever the time zone", () => {
    expect(formatDate("2026-01-01")).toContain("2026");
    expect(formatDate("2026-01-01")).not.toContain("2025");
  });
});

describe("files and paths", () => {
  it("accepts the upload endpoint's extensions", () => {
    const ok = (name: string) => fileProblem({ name, size: 1 }, null) === null;
    expect(["a.PDF", "b.docx", "c.md", "d.markdown", "e.txt"].every(ok)).toBe(true);
    expect(["a.doc", "b.exe", "pdf", "c.pdf.zip"].some(ok)).toBe(false);
  });

  it("checks a picked file against the upload limits", () => {
    const limits = { max_upload_bytes: 25 * 1024 * 1024, extensions: [".pdf", ".txt"] };
    expect(fileProblem({ name: "a.pdf", size: 10 }, limits)).toBeNull();
    expect(fileProblem({ name: "a.docx", size: 10 }, limits)).toMatch(/Choose a PDF/);
    expect(fileProblem({ name: "a.txt", size: 0 }, limits)).toBe("That file is empty.");
    expect(fileProblem({ name: "a.pdf", size: 30 * 1024 * 1024 }, limits)).toBe(
      "That file is 30 MB; the limit is 25 MB.",
    );
    // Limits not loaded (yet): the extension check still applies, the server checks the size.
    expect(fileProblem({ name: "a.pdf", size: 30 * 1024 * 1024 }, null)).toBeNull();
    expect(fileProblem({ name: "a.exe", size: 1 }, null)).toMatch(/Choose a PDF/);
  });

  it("builds download paths and recognises ids", () => {
    const id = "0b8f6c1e-2d3a-4c5b-9e7f-1a2b3c4d5e6f";
    expect(downloadPath(id)).toBe(`/api/v1/documents/${id}/download`);
    expect(downloadPath(id, 2)).toBe(`/api/v1/documents/${id}/download?version=2`);
    expect(isUuid(id)).toBe(true);
    expect(isUuid("../admin")).toBe(false);
  });

  it("finds the version search serves", () => {
    expect(
      searchableVersion([version(3, false), version(2, true), version(1, true)])?.version_no,
    ).toBe(2);
    expect(searchableVersion([version(1, false)])).toBeUndefined();
  });
});

describe("error messages", () => {
  it("uses the API's explanation for rejected files", () => {
    expect(problemCode(problem(409))).toBe("duplicate-document");
    expect(uploadErrorMessage(problem(409, { detail: "It was uploaded as Leave policy." }))).toBe(
      "This file is already in the Knowledge Hub. It was uploaded as Leave policy.",
    );
    expect(uploadErrorMessage(problem(413))).toBe("This file is already in the Knowledge Hub");
  });

  it("explains sessions, roles and outages without server wording", () => {
    expect(uploadErrorMessage(new ApiError("x", 401))).toMatch(/session has expired/);
    expect(uploadErrorMessage(new ApiError("x", 403))).toMatch(/role cannot upload/);
    expect(uploadErrorMessage(new ApiError("x", null))).toMatch(/could not be reached/);
    expect(uploadErrorMessage(new ApiError("x", 500))).toBe("The upload failed. Please try again.");
    expect(uploadErrorMessage(new Error("boom"))).toBe("The upload failed. Please try again.");
  });

  it("words other failures by action", () => {
    expect(requestErrorMessage(new ApiError("x", 403), "delete this document")).toBe(
      "Your role cannot delete this document.",
    );
    expect(requestErrorMessage(new ApiError("x", 404), "save")).toBe(
      "This document no longer exists.",
    );
    expect(requestErrorMessage(new ApiError("x", 500), "save the changes")).toBe(
      "Could not save the changes. Please try again.",
    );
  });
});
