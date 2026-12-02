"use client";

import {
  ArrowLeft,
  CircleAlert,
  CircleCheck,
  Download,
  LoaderCircle,
  Pencil,
  RotateCw,
  Trash2,
  Upload,
} from "lucide-react";
import Link from "next/link";
import { useRouter } from "next/navigation";
import { useEffect, useId, useState } from "react";

import { UploadDialog } from "@/components/knowledge/upload-dialog";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import { NativeSelect } from "@/components/ui/native-select";
import { Skeleton } from "@/components/ui/skeleton";
import { ApiError, type Schemas } from "@/lib/api/client";
import { browserApi } from "@/lib/api/browser";
import type { Me } from "@/lib/auth/session";
import {
  DOCUMENT_TYPES,
  POLL_INTERVAL_MS,
  canManageDocuments,
  documentTypeLabel,
  downloadPath,
  formatBytes,
  formatDate,
  formatDateTime,
  isInProgress,
  isUuid,
  requestErrorMessage,
  searchableVersion,
  statusBadge,
  type DocumentDetail,
  type DocumentType,
  type IngestionJob,
  type VersionDetail,
} from "@/lib/knowledge";

type Loaded =
  | { state: "loading" }
  | { state: "ready"; doc: DocumentDetail }
  | { state: "missing" }
  | { state: "error"; message: string };

/** Start a download of a stored original. The page stays where it is (attachment). */
async function startDownload(documentId: string, versionNo?: number): Promise<void> {
  // A plain link cannot refresh an expired session; make sure it is fresh first.
  await browserApi().request("/me");
  const link = document.createElement("a");
  link.href = downloadPath(documentId, versionNo);
  link.rel = "noopener";
  document.body.append(link);
  link.click();
  link.remove();
}

export function DocumentDetailView({ documentId, me }: { documentId: string; me: Me }) {
  const canManage = canManageDocuments(me.role);
  const router = useRouter();
  const [loaded, setLoaded] = useState<Loaded>(
    isUuid(documentId) ? { state: "loading" } : { state: "missing" },
  );
  const [reloads, setReloads] = useState(0);
  const [actionError, setActionError] = useState<string | null>(null);
  const [editing, setEditing] = useState(false);
  const [busy, setBusy] = useState<string | null>(null);

  useEffect(() => {
    if (!isUuid(documentId)) return;
    let cancelled = false;
    browserApi()
      .request<DocumentDetail>(`/documents/${documentId}`)
      .then((doc) => {
        if (!cancelled) setLoaded({ state: "ready", doc });
      })
      .catch((err: unknown) => {
        if (cancelled) return;
        if (err instanceof ApiError && (err.status === 404 || err.status === 422)) {
          setLoaded({ state: "missing" });
        } else {
          setLoaded((prev) =>
            prev.state === "ready"
              ? prev // keep showing it; a later poll may succeed
              : { state: "error", message: requestErrorMessage(err, "load this document") },
          );
        }
      });
    return () => {
      cancelled = true;
    };
  }, [documentId, reloads]);

  // Poll while the newest version is still being processed.
  const doc = loaded.state === "ready" ? loaded.doc : null;
  const processing = doc !== null && isInProgress(doc.status);
  useEffect(() => {
    if (!processing) return;
    const timer = setTimeout(() => setReloads((n) => n + 1), POLL_INTERVAL_MS);
    return () => clearTimeout(timer);
  }, [processing, loaded]);

  if (loaded.state === "loading") return <DetailSkeleton />;
  if (loaded.state === "missing") {
    return (
      <Centered>
        <p className="text-sm font-medium">Document not found</p>
        <p className="text-muted-foreground text-sm">
          It may have been deleted, or it belongs to another organisation.
        </p>
        <BackLink />
      </Centered>
    );
  }
  if (loaded.state === "error") {
    return (
      <Centered>
        <p className="text-sm" role="alert">
          {loaded.message}
        </p>
        <Button variant="outline" size="sm" onClick={() => setReloads((n) => n + 1)}>
          Try again
        </Button>
      </Centered>
    );
  }

  const current = loaded.doc;
  const latest: VersionDetail | undefined = current.versions[0]; // newest first
  const served = searchableVersion(current.versions);
  const badge = statusBadge(current.status);

  async function act(name: string, action: string, work: () => Promise<void>) {
    setBusy(name);
    setActionError(null);
    try {
      await work();
    } catch (err) {
      setActionError(requestErrorMessage(err, action));
    } finally {
      setBusy(null);
    }
  }

  const download = (versionNo?: number) =>
    act(`download-${versionNo ?? "latest"}`, "download the file", () =>
      startDownload(current.id, versionNo),
    );

  const retry = (job: IngestionJob) =>
    act(`retry-${job.id}`, "retry processing", async () => {
      await browserApi().request(`/ingestion-jobs/${job.id}/retry`, { method: "POST" });
      setReloads((n) => n + 1);
    });

  return (
    <div className="mx-auto flex max-w-4xl flex-col gap-6">
      <BackLink />

      <div className="flex flex-col gap-4 sm:flex-row sm:items-start sm:justify-between">
        <div className="min-w-0 space-y-2">
          <h1 className="text-2xl font-semibold tracking-tight break-words">{current.title}</h1>
          <div className="flex flex-wrap items-center gap-2 text-sm">
            <Badge variant={badge.variant}>{badge.label}</Badge>
            <Badge variant="outline">{documentTypeLabel(current.doc_type)}</Badge>
            <span className="text-muted-foreground">
              Added {formatDateTime(current.created_at)}
            </span>
          </div>
        </div>
        <div className="flex shrink-0 flex-wrap gap-2">
          <Button variant="outline" onClick={() => download()} disabled={busy !== null || !latest}>
            <Download />
            Download
          </Button>
          {canManage && (
            <>
              <Button variant="outline" onClick={() => setEditing(true)} disabled={editing}>
                <Pencil />
                Edit
              </Button>
              <UploadDialog
                target={{ kind: "version", documentId: current.id, title: current.title }}
                onUploaded={() => setReloads((n) => n + 1)}
                trigger={(open) => (
                  <Button variant="outline" onClick={open}>
                    <Upload />
                    New version
                  </Button>
                )}
              />
              <DeleteDocument
                title={current.title}
                onDeleted={async () => {
                  await browserApi().request<void>(`/documents/${current.id}`, {
                    method: "DELETE",
                  });
                  router.push("/knowledge");
                }}
              />
            </>
          )}
        </div>
      </div>

      {actionError && (
        <p className="text-destructive text-sm" role="alert">
          {actionError}
        </p>
      )}

      {editing && (
        <EditDocument
          doc={current}
          onCancel={() => setEditing(false)}
          onSaved={(saved) => {
            setLoaded({ state: "ready", doc: { ...current, ...saved } });
            setEditing(false);
          }}
        />
      )}

      <SearchStatus
        doc={current}
        latest={latest}
        served={served}
        canManage={canManage}
        retrying={busy?.startsWith("retry-") ?? false}
        onRetry={retry}
      />

      <Card>
        <CardHeader>
          <CardTitle>Versions</CardTitle>
        </CardHeader>
        <CardContent className="p-0">
          <ul className="divide-y">
            {current.versions.map((version) => (
              <VersionRow
                key={version.id}
                version={version}
                isLatest={version.id === latest?.id}
                isServed={version.id === served?.id}
                downloading={busy === `download-${version.version_no}`}
                onDownload={() => download(version.version_no)}
              />
            ))}
          </ul>
        </CardContent>
      </Card>
    </div>
  );
}

function SearchStatus({
  doc,
  latest,
  served,
  canManage,
  retrying,
  onRetry,
}: {
  doc: DocumentDetail;
  latest: VersionDetail | undefined;
  served: VersionDetail | undefined;
  canManage: boolean;
  retrying: boolean;
  onRetry: (job: IngestionJob) => void;
}) {
  const job = latest?.latest_job ?? null;
  const fallback =
    served && served.id !== latest?.id
      ? ` Search keeps using version ${served.version_no} until then.`
      : "";

  if (doc.status === "failed") {
    return (
      <Callout tone="error" icon={<CircleAlert />}>
        <div className="flex flex-col gap-2">
          <p className="font-medium">Processing failed</p>
          <p>
            {job?.error_detail ?? "The document could not be processed."}
            {served
              ? ` Search still uses version ${served.version_no}.`
              : " It cannot be searched yet."}
          </p>
          {canManage && job?.status === "failed" && (
            <div>
              <Button size="sm" variant="outline" onClick={() => onRetry(job)} disabled={retrying}>
                <RotateCw />
                {retrying ? "Retrying…" : "Retry"}
              </Button>
            </div>
          )}
        </div>
      </Callout>
    );
  }
  if (isInProgress(doc.status)) {
    return (
      <Callout tone="info" icon={<LoaderCircle className="animate-spin" />}>
        <p>
          <span className="font-medium">
            {doc.status === "queued" ? "Waiting to be processed." : "Processing."}
          </span>{" "}
          Version {latest?.version_no} becomes searchable once it is indexed.{fallback}
          {job?.error_detail && <span className="block pt-1">{job.error_detail}</span>}
        </p>
      </Callout>
    );
  }
  return (
    <Callout tone="ok" icon={<CircleCheck />}>
      <p>
        <span className="font-medium">Searchable.</span>{" "}
        {served ? `The assistant answers from version ${served.version_no}.` : ""}
      </p>
    </Callout>
  );
}

function VersionRow({
  version,
  isLatest,
  isServed,
  downloading,
  onDownload,
}: {
  version: VersionDetail;
  isLatest: boolean;
  isServed: boolean;
  downloading: boolean;
  onDownload: () => void;
}) {
  const job = version.latest_job;
  const details = [
    formatBytes(version.size_bytes),
    version.page_count ? `${version.page_count} pages` : null,
    `uploaded ${formatDateTime(version.created_at)}`,
    version.effective_date ? `effective ${formatDate(version.effective_date)}` : null,
  ].filter(Boolean);
  return (
    <li className="flex flex-col gap-2 px-4 py-3 sm:flex-row sm:items-center sm:justify-between">
      <div className="min-w-0 space-y-1">
        <div className="flex flex-wrap items-center gap-2">
          <span className="font-medium">Version {version.version_no}</span>
          {isLatest && <Badge variant="secondary">Latest</Badge>}
          {isServed && <Badge>Searchable</Badge>}
          {job && !isServed && <JobBadge job={job} />}
        </div>
        <p className="truncate text-sm">{version.original_filename}</p>
        <p className="text-muted-foreground text-xs">{details.join(" · ")}</p>
        {job?.status === "failed" && job.error_detail && (
          <p className="text-destructive text-xs">{job.error_detail}</p>
        )}
      </div>
      <Button
        variant="ghost"
        size="sm"
        onClick={onDownload}
        disabled={downloading}
        aria-label={`Download version ${version.version_no}`}
      >
        <Download />
        Download
      </Button>
    </li>
  );
}

function JobBadge({ job }: { job: IngestionJob }) {
  switch (job.status) {
    case "queued":
      return <Badge variant="secondary">Queued</Badge>;
    case "running":
      return <Badge variant="secondary">Processing</Badge>;
    case "failed":
      return <Badge variant="destructive">Failed</Badge>;
    case "succeeded":
      return <Badge variant="outline">Replaced</Badge>;
  }
}

function EditDocument({
  doc,
  onCancel,
  onSaved,
}: {
  doc: DocumentDetail;
  onCancel: () => void;
  onSaved: (saved: Schemas["DocumentOut"]) => void;
}) {
  const ids = useId();
  const [title, setTitle] = useState(doc.title);
  const [docType, setDocType] = useState<DocumentType>(doc.doc_type);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);

  async function onSubmit(event: React.FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const changes: Schemas["DocumentUpdate"] = {};
    if (title.trim() !== doc.title) changes.title = title.trim();
    if (docType !== doc.doc_type) changes.doc_type = docType;
    if (!title.trim()) {
      setError("The title cannot be empty.");
      return;
    }
    if (Object.keys(changes).length === 0) {
      onCancel();
      return;
    }
    setSaving(true);
    setError(null);
    try {
      const saved = await browserApi().request<Schemas["DocumentOut"]>(`/documents/${doc.id}`, {
        method: "PATCH",
        body: changes,
      });
      onSaved(saved);
    } catch (err) {
      setError(requestErrorMessage(err, "save the changes"));
      setSaving(false);
    }
  }

  return (
    <Card>
      <CardHeader>
        <CardTitle>Edit details</CardTitle>
      </CardHeader>
      <CardContent>
        <form onSubmit={onSubmit} className="flex flex-col gap-4">
          <div className="grid gap-4 sm:grid-cols-[1fr_12rem]">
            <div className="flex flex-col gap-2">
              <label htmlFor={`${ids}-title`} className="text-sm font-medium">
                Title
              </label>
              <Input
                id={`${ids}-title`}
                value={title}
                maxLength={300}
                required
                disabled={saving}
                onChange={(e) => setTitle(e.target.value)}
              />
            </div>
            <div className="flex flex-col gap-2">
              <label htmlFor={`${ids}-type`} className="text-sm font-medium">
                Type
              </label>
              <NativeSelect
                id={`${ids}-type`}
                value={docType}
                disabled={saving}
                onChange={(e) => setDocType(e.target.value as DocumentType)}
              >
                {DOCUMENT_TYPES.map((t) => (
                  <option key={t.value} value={t.value}>
                    {t.label}
                  </option>
                ))}
              </NativeSelect>
            </div>
          </div>
          {error && (
            <p className="text-destructive text-sm" role="alert">
              {error}
            </p>
          )}
          <div className="flex gap-2">
            <Button type="submit" disabled={saving}>
              {saving ? "Saving…" : "Save"}
            </Button>
            <Button type="button" variant="outline" onClick={onCancel} disabled={saving}>
              Cancel
            </Button>
          </div>
        </form>
      </CardContent>
    </Card>
  );
}

function DeleteDocument({ title, onDeleted }: { title: string; onDeleted: () => Promise<void> }) {
  const [open, setOpen] = useState(false);
  const [deleting, setDeleting] = useState(false);
  const [error, setError] = useState<string | null>(null);

  async function confirm() {
    setDeleting(true);
    setError(null);
    try {
      await onDeleted();
    } catch (err) {
      setError(requestErrorMessage(err, "delete this document"));
      setDeleting(false);
    }
  }

  return (
    <Dialog
      open={open}
      onOpenChange={(next) => {
        if (deleting) return;
        setOpen(next);
        if (!next) setError(null);
      }}
    >
      <Button variant="destructive" onClick={() => setOpen(true)}>
        <Trash2 />
        Delete
      </Button>
      <DialogContent showCloseButton={!deleting}>
        <DialogHeader>
          <DialogTitle>Delete this document?</DialogTitle>
          <DialogDescription>
            “{title}” and all its versions leave the Knowledge Hub, and the assistant stops using it
            straight away. This cannot be undone.
          </DialogDescription>
        </DialogHeader>
        {error && (
          <p className="text-destructive text-sm" role="alert">
            {error}
          </p>
        )}
        <DialogFooter>
          <Button variant="outline" onClick={() => setOpen(false)} disabled={deleting}>
            Cancel
          </Button>
          <Button variant="destructive" onClick={confirm} disabled={deleting}>
            {deleting ? "Deleting…" : "Delete"}
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}

function Callout({
  tone,
  icon,
  children,
}: {
  tone: "ok" | "info" | "error";
  icon: React.ReactNode;
  children: React.ReactNode;
}) {
  const tones = {
    ok: "border-border",
    info: "border-border bg-muted/40",
    error: "border-destructive/30 bg-destructive/5 text-destructive",
  } as const;
  return (
    <div
      className={`flex items-start gap-3 rounded-xl border p-4 text-sm [&>svg]:mt-0.5 [&>svg]:size-4 [&>svg]:shrink-0 ${tones[tone]}`}
      role={tone === "error" ? "alert" : "status"}
    >
      {icon}
      {children}
    </div>
  );
}

function BackLink() {
  return (
    <Link
      href="/knowledge"
      className="text-muted-foreground hover:text-foreground inline-flex w-fit items-center gap-1 text-sm"
    >
      <ArrowLeft className="size-4" aria-hidden />
      Knowledge Hub
    </Link>
  );
}

function Centered({ children }: { children: React.ReactNode }) {
  return (
    <div className="mx-auto flex max-w-md flex-col items-center gap-3 py-16 text-center">
      {children}
    </div>
  );
}

export function DetailSkeleton() {
  return (
    <div className="mx-auto flex max-w-4xl flex-col gap-6" aria-busy="true" aria-label="Loading">
      <Skeleton className="h-4 w-28" />
      <Skeleton className="h-8 w-2/3" />
      <Skeleton className="h-16 w-full" />
      <Skeleton className="h-48 w-full" />
    </div>
  );
}
