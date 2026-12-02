"use client";

import { FileText, Search, Upload, X } from "lucide-react";
import Link from "next/link";
import { usePathname, useRouter, useSearchParams } from "next/navigation";
import { useEffect, useState } from "react";

import { UploadDialog } from "@/components/knowledge/upload-dialog";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { NativeSelect } from "@/components/ui/native-select";
import { Skeleton } from "@/components/ui/skeleton";
import { browserApi } from "@/lib/api/browser";
import { useOptionalSession, type Me } from "@/lib/auth/session";
import {
  DOCUMENT_TYPES,
  LISTED_STATUSES,
  MAX_PAGE_SIZE,
  PAGE_SIZE,
  POLL_INTERVAL_MS,
  canManageDocuments,
  documentTypeLabel,
  documentsQuery,
  filtersFromSearch,
  formatBytes,
  formatDateTime,
  isInProgress,
  mergeRefreshedPage,
  requestErrorMessage,
  searchFromFilters,
  statusBadge,
  type DocumentPage,
  type DocumentStatus,
  type DocumentSummary,
  type DocumentType,
  type ListFilters,
} from "@/lib/knowledge";

const SEARCH_DEBOUNCE_MS = 300;

/** The documents of the signed-in user's organisation, newest first, with filters in the URL. */
export function DocumentsList() {
  // Prerendering renders pages without a session: show the skeleton until there is one.
  const session = useOptionalSession();
  return session ? <DocumentsListView me={session.me} /> : <ListSkeleton />;
}

function DocumentsListView({ me }: { me: Me }) {
  const canManage = canManageDocuments(me.role);
  const router = useRouter();
  const pathname = usePathname();
  const searchParams = useSearchParams();
  const filters = filtersFromSearch(searchParams);
  const filterKey = searchFromFilters(filters);
  const filtered = filterKey !== "";

  const [list, setList] = useState<{ key: string; page: DocumentPage } | null>(null);
  const [failure, setFailure] = useState<{ key: string; message: string } | null>(null);
  const [reloads, setReloads] = useState(0);
  const [missedPolls, setMissedPolls] = useState(0);
  const [loadingMore, setLoadingMore] = useState(false);
  const [moreError, setMoreError] = useState<string | null>(null);

  // The search box follows the URL (back/forward) but is debounced on the way out.
  const [query, setQuery] = useState(filters.q);
  const [urlQuery, setUrlQuery] = useState(filters.q);
  if (filters.q !== urlQuery) {
    setUrlQuery(filters.q);
    if (filters.q !== query.trim()) setQuery(filters.q);
  }

  const page = list?.key === filterKey ? list.page : null;
  const error = failure?.key === filterKey ? failure.message : null;

  function navigate(next: ListFilters) {
    const search = searchFromFilters(next);
    router.replace(search ? `${pathname}?${search}` : pathname, { scroll: false });
  }

  useEffect(() => {
    if (query.trim() === filters.q.trim()) return;
    const timer = setTimeout(() => navigate({ ...filters, q: query }), SEARCH_DEBOUNCE_MS);
    return () => clearTimeout(timer);
    // eslint-disable-next-line react-hooks/exhaustive-deps -- filters are derived from filterKey
  }, [query, filterKey]);

  // First page, again whenever the filters change or an upload lands.
  useEffect(() => {
    let cancelled = false;
    const current = filtersFromSearch(new URLSearchParams(filterKey));
    browserApi()
      .request<DocumentPage>(`/documents?${documentsQuery(current)}`)
      .then((fresh) => {
        if (cancelled) return;
        setList({ key: filterKey, page: fresh });
        setFailure(null);
      })
      .catch((err: unknown) => {
        if (!cancelled)
          setFailure({ key: filterKey, message: requestErrorMessage(err, "load documents") });
      });
    return () => {
      cancelled = true;
    };
  }, [filterKey, reloads]);

  // While anything listed is still being processed, refresh the loaded rows every few seconds.
  const polling = page?.items.some((d) => isInProgress(d.status)) ?? false;
  const loaded = page?.items.length ?? 0;
  useEffect(() => {
    if (!polling) return;
    let cancelled = false;
    const requested = Math.min(MAX_PAGE_SIZE, Math.max(PAGE_SIZE, loaded));
    const current = filtersFromSearch(new URLSearchParams(filterKey));
    const timer = setTimeout(() => {
      browserApi()
        .request<DocumentPage>(`/documents?${documentsQuery(current, { limit: requested })}`)
        .then((fresh) => {
          if (cancelled) return;
          setList((prev) =>
            prev && prev.key === filterKey
              ? { key: filterKey, page: mergeRefreshedPage(prev.page, fresh, requested) }
              : prev,
          );
        })
        .catch(() => {
          // A missed poll is harmless; counting it schedules the next one.
          if (!cancelled) setMissedPolls((n) => n + 1);
        });
    }, POLL_INTERVAL_MS);
    return () => {
      cancelled = true;
      clearTimeout(timer);
    };
  }, [polling, loaded, filterKey, list, missedPolls]);

  async function loadMore() {
    if (!page?.next_cursor) return;
    setLoadingMore(true);
    setMoreError(null);
    try {
      const next = await browserApi().request<DocumentPage>(
        `/documents?${documentsQuery(filters, { cursor: page.next_cursor })}`,
      );
      setList((prev) => {
        if (!prev || prev.key !== filterKey) return prev;
        const seen = new Set(prev.page.items.map((d) => d.id));
        return {
          key: filterKey,
          page: {
            items: [...prev.page.items, ...next.items.filter((d) => !seen.has(d.id))],
            next_cursor: next.next_cursor,
          },
        };
      });
    } catch (err) {
      setMoreError(requestErrorMessage(err, "load more documents"));
    } finally {
      setLoadingMore(false);
    }
  }

  return (
    <div className="mx-auto flex max-w-5xl flex-col gap-6">
      <div className="flex flex-col gap-4 sm:flex-row sm:items-end sm:justify-between">
        <div className="space-y-1">
          <h1 className="text-2xl font-semibold tracking-tight">Knowledge Hub</h1>
          <p className="text-muted-foreground text-sm">
            Your organisation&apos;s policies, handbooks and procedures. A document can be searched
            once it has been processed.
          </p>
        </div>
        {canManage && (
          <UploadDialog
            target={{ kind: "document" }}
            onUploaded={() => {
              if (filtered) navigate({});
              setReloads((n) => n + 1);
            }}
            trigger={(open) => (
              <Button onClick={open} className="shrink-0">
                <Upload />
                Upload document
              </Button>
            )}
          />
        )}
      </div>

      <div className="flex flex-col gap-2 sm:flex-row" role="search">
        <div className="relative flex-1">
          <Search
            aria-hidden
            className="text-muted-foreground pointer-events-none absolute top-1/2 left-2.5 size-4 -translate-y-1/2"
          />
          <Input
            type="search"
            aria-label="Search titles"
            placeholder="Search titles"
            value={query}
            onChange={(e) => setQuery(e.target.value)}
            className="pl-8"
          />
        </div>
        <NativeSelect
          aria-label="Type"
          value={filters.docType}
          onChange={(e) => navigate({ ...filters, docType: e.target.value as DocumentType | "" })}
          className="sm:w-40"
        >
          <option value="">All types</option>
          {DOCUMENT_TYPES.map((t) => (
            <option key={t.value} value={t.value}>
              {t.label}
            </option>
          ))}
        </NativeSelect>
        <NativeSelect
          aria-label="Status"
          value={filters.status}
          onChange={(e) => navigate({ ...filters, status: e.target.value as DocumentStatus | "" })}
          className="sm:w-40"
        >
          <option value="">All statuses</option>
          {LISTED_STATUSES.map((s) => (
            <option key={s.value} value={s.value}>
              {s.label}
            </option>
          ))}
        </NativeSelect>
        {filtered && (
          <Button
            variant="ghost"
            onClick={() => {
              setQuery("");
              navigate({});
            }}
          >
            <X />
            Clear
          </Button>
        )}
      </div>

      {error ? (
        <div className="flex flex-col items-start gap-3 rounded-xl border p-6" role="alert">
          <p className="text-sm">{error}</p>
          <Button variant="outline" size="sm" onClick={() => setReloads((n) => n + 1)}>
            Try again
          </Button>
        </div>
      ) : page === null ? (
        <ListSkeleton />
      ) : page.items.length === 0 ? (
        <EmptyState filtered={filtered} canManage={canManage} />
      ) : (
        <>
          <DocumentsTable documents={page.items} />
          {page.next_cursor && (
            <div className="flex flex-col items-center gap-2">
              <Button variant="outline" onClick={loadMore} disabled={loadingMore}>
                {loadingMore ? "Loading…" : "Load more"}
              </Button>
              {moreError && (
                <p className="text-destructive text-sm" role="alert">
                  {moreError}
                </p>
              )}
            </div>
          )}
        </>
      )}
    </div>
  );
}

function DocumentsTable({ documents }: { documents: DocumentSummary[] }) {
  return (
    <div className="overflow-x-auto rounded-xl border">
      <table className="w-full text-sm">
        <thead className="bg-muted/40 text-muted-foreground text-left text-xs">
          <tr>
            <th scope="col" className="px-4 py-2.5 font-medium">
              Document
            </th>
            <th scope="col" className="px-4 py-2.5 font-medium">
              Type
            </th>
            <th scope="col" className="px-4 py-2.5 font-medium">
              Status
            </th>
            <th scope="col" className="hidden px-4 py-2.5 font-medium md:table-cell">
              Size
            </th>
            <th scope="col" className="hidden px-4 py-2.5 font-medium lg:table-cell">
              Updated
            </th>
          </tr>
        </thead>
        <tbody className="divide-y">
          {documents.map((doc) => (
            <DocumentRow key={doc.id} doc={doc} />
          ))}
        </tbody>
      </table>
    </div>
  );
}

function DocumentRow({ doc }: { doc: DocumentSummary }) {
  const badge = statusBadge(doc.status);
  const version = doc.latest_version;
  const failedReason = doc.status === "failed" ? doc.latest_job?.error_detail : null;
  return (
    <tr className="hover:bg-muted/30 align-top">
      <td className="max-w-0 px-4 py-3 sm:w-1/2">
        <Link
          href={`/knowledge/${doc.id}`}
          className="flex items-start gap-2 font-medium hover:underline"
        >
          <FileText className="text-muted-foreground mt-0.5 size-4 shrink-0" aria-hidden />
          <span className="truncate">{doc.title}</span>
        </Link>
        {version && (
          <p className="text-muted-foreground mt-0.5 truncate pl-6 text-xs">
            {version.original_filename}
            {version.version_no > 1 && ` · version ${version.version_no}`}
          </p>
        )}
        {failedReason && <p className="text-destructive mt-1 pl-6 text-xs">{failedReason}</p>}
      </td>
      <td className="px-4 py-3 whitespace-nowrap">{documentTypeLabel(doc.doc_type)}</td>
      <td className="px-4 py-3">
        <Badge variant={badge.variant}>{badge.label}</Badge>
      </td>
      <td className="text-muted-foreground hidden px-4 py-3 whitespace-nowrap md:table-cell">
        {version ? formatBytes(version.size_bytes) : "—"}
      </td>
      <td className="text-muted-foreground hidden px-4 py-3 whitespace-nowrap lg:table-cell">
        {formatDateTime(doc.updated_at)}
      </td>
    </tr>
  );
}

function EmptyState({ filtered, canManage }: { filtered: boolean; canManage: boolean }) {
  return (
    <div className="flex flex-col items-center gap-2 rounded-xl border border-dashed px-6 py-12 text-center">
      <FileText className="text-muted-foreground size-8" aria-hidden />
      {filtered ? (
        <p className="text-sm font-medium">No documents match these filters.</p>
      ) : (
        <>
          <p className="text-sm font-medium">No documents yet</p>
          <p className="text-muted-foreground max-w-sm text-sm">
            {canManage
              ? "Upload a policy, handbook or procedure to get started."
              : "An editor or admin in your organisation can upload the first one."}
          </p>
        </>
      )}
    </div>
  );
}

export function ListSkeleton() {
  return (
    <div
      className="flex flex-col gap-2 rounded-xl border p-4"
      aria-busy="true"
      aria-label="Loading"
    >
      {Array.from({ length: 5 }, (_, i) => (
        <Skeleton key={i} className="h-10 w-full" />
      ))}
    </div>
  );
}
