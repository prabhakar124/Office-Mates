"use client";

import { FileUp, Upload } from "lucide-react";
import { useId, useRef, useState } from "react";

import { Button } from "@/components/ui/button";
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
import { browserApi } from "@/lib/api/browser";
import type { Schemas } from "@/lib/api/client";
import { isAbortError, uploadForm } from "@/lib/api/upload";
import {
  ACCEPT_ATTRIBUTE,
  DOCUMENT_TYPES,
  fileProblem,
  formatBytes,
  uploadErrorMessage,
  type DocumentType,
  type UploadLimits,
} from "@/lib/knowledge";

export type UploadResult = Schemas["UploadOut"];

/** A new document, or a newer version of an existing one. */
export type UploadTarget =
  { kind: "document" } | { kind: "version"; documentId: string; title: string };

let limitsRequest: Promise<UploadLimits> | null = null;

/** The API's upload limits, fetched once per page load (again after a failure). */
function loadUploadLimits(): Promise<UploadLimits> {
  limitsRequest ??= browserApi()
    .request<UploadLimits>("/documents/limits")
    .catch((err: unknown) => {
      limitsRequest = null;
      throw err;
    });
  return limitsRequest;
}

export function UploadDialog({
  target,
  onUploaded,
  trigger,
}: {
  target: UploadTarget;
  onUploaded: (result: UploadResult) => void;
  /** The button that opens the dialog. */
  trigger: (open: () => void) => React.ReactNode;
}) {
  const ids = useId();
  const inputRef = useRef<HTMLInputElement>(null);
  const abortRef = useRef<AbortController | null>(null);
  const [open, setOpen] = useState(false);
  const [file, setFile] = useState<File | null>(null);
  const [title, setTitle] = useState("");
  const [docType, setDocType] = useState<DocumentType>("other");
  const [effectiveDate, setEffectiveDate] = useState("");
  const [dragging, setDragging] = useState(false);
  const [progress, setProgress] = useState<number | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [limits, setLimits] = useState<UploadLimits | null>(null);
  const uploading = progress !== null;
  const isVersion = target.kind === "version";

  function reset() {
    setFile(null);
    setTitle("");
    setDocType("other");
    setEffectiveDate("");
    setProgress(null);
    setError(null);
    if (inputRef.current) inputRef.current.value = "";
  }

  function onOpenChange(next: boolean) {
    if (!next && uploading) return; // cancel the upload first
    setOpen(next);
    if (!next) reset();
  }

  function openDialog() {
    setOpen(true);
    // Without the limits the size is checked by the server only; nothing else changes.
    loadUploadLimits().then(setLimits, () => {});
  }

  function choose(picked: File | undefined) {
    setError(null);
    if (!picked) return;
    const problem = fileProblem(picked, limits);
    setFile(problem ? null : picked);
    setError(problem);
  }

  async function onSubmit(event: React.FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!file) {
      setError("Choose a file to upload.");
      return;
    }
    const problem = fileProblem(file, limits); // the limits may have arrived after the pick
    if (problem) {
      setError(problem);
      return;
    }
    const form = new FormData();
    form.set("file", file);
    if (!isVersion) {
      if (title.trim()) form.set("title", title.trim());
      form.set("doc_type", docType);
    }
    if (effectiveDate) form.set("effective_date", effectiveDate);
    const path =
      target.kind === "version"
        ? `/documents/${encodeURIComponent(target.documentId)}/versions`
        : "/documents";

    const controller = new AbortController();
    abortRef.current = controller;
    setError(null);
    setProgress(0);
    try {
      const result = await uploadForm<UploadResult>(path, form, {
        onProgress: setProgress,
        signal: controller.signal,
      });
      setOpen(false);
      reset();
      onUploaded(result);
    } catch (err) {
      setProgress(null);
      if (!isAbortError(err)) setError(uploadErrorMessage(err));
    } finally {
      abortRef.current = null;
    }
  }

  const fileInputId = `${ids}-file`;
  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      {trigger(openDialog)}
      <DialogContent showCloseButton={!uploading}>
        <DialogHeader>
          <DialogTitle>{isVersion ? "Upload a new version" : "Upload a document"}</DialogTitle>
          <DialogDescription>
            {isVersion
              ? `Replaces the searchable copy of “${target.title}” once it has been processed. Earlier versions are kept.`
              : "PDF, Word (.docx), Markdown or text. It becomes searchable once it has been processed."}
            {limits && ` Up to ${formatBytes(limits.max_upload_bytes)}.`}
          </DialogDescription>
        </DialogHeader>

        <form onSubmit={onSubmit} className="flex flex-col gap-4" noValidate>
          <label
            htmlFor={fileInputId}
            onDragOver={(e) => {
              e.preventDefault();
              if (!uploading) setDragging(true);
            }}
            onDragLeave={() => setDragging(false)}
            onDrop={(e) => {
              e.preventDefault();
              setDragging(false);
              if (!uploading) choose(e.dataTransfer.files[0]);
            }}
            data-dragging={dragging || undefined}
            className="border-input hover:bg-muted/50 data-dragging:border-ring data-dragging:bg-muted/50 flex cursor-pointer flex-col items-center gap-2 rounded-lg border border-dashed px-4 py-6 text-center transition-colors"
          >
            <FileUp className="text-muted-foreground size-6" aria-hidden />
            {file ? (
              <span className="flex flex-col">
                <span className="font-medium break-all">{file.name}</span>
                <span className="text-muted-foreground text-xs">
                  {formatBytes(file.size)} · click to choose another
                </span>
              </span>
            ) : (
              <span>
                <span className="font-medium">Choose a file</span>
                <span className="text-muted-foreground"> or drag it here</span>
              </span>
            )}
            <input
              ref={inputRef}
              id={fileInputId}
              name="file"
              type="file"
              accept={ACCEPT_ATTRIBUTE}
              className="sr-only"
              disabled={uploading}
              onChange={(e) => choose(e.target.files?.[0])}
            />
          </label>

          {!isVersion && (
            <div className="grid gap-4 sm:grid-cols-2">
              <div className="flex flex-col gap-2 sm:col-span-2">
                <label htmlFor={`${ids}-title`} className="text-sm font-medium">
                  Title <span className="text-muted-foreground font-normal">(optional)</span>
                </label>
                <Input
                  id={`${ids}-title`}
                  value={title}
                  maxLength={300}
                  placeholder="Defaults to the file name"
                  disabled={uploading}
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
                  disabled={uploading}
                  onChange={(e) => setDocType(e.target.value as DocumentType)}
                >
                  {DOCUMENT_TYPES.map((t) => (
                    <option key={t.value} value={t.value}>
                      {t.label}
                    </option>
                  ))}
                </NativeSelect>
              </div>
              <EffectiveDate
                id={`${ids}-date`}
                value={effectiveDate}
                disabled={uploading}
                onChange={setEffectiveDate}
              />
            </div>
          )}
          {isVersion && (
            <EffectiveDate
              id={`${ids}-date`}
              value={effectiveDate}
              disabled={uploading}
              onChange={setEffectiveDate}
            />
          )}

          {uploading && (
            <div className="flex flex-col gap-1.5" aria-live="polite">
              <div
                role="progressbar"
                aria-label="Upload progress"
                aria-valuemin={0}
                aria-valuemax={100}
                aria-valuenow={Math.round(progress * 100)}
                className="bg-muted h-1.5 overflow-hidden rounded-full"
              >
                <div
                  className="bg-primary h-full transition-[width] duration-200"
                  style={{ width: `${Math.round(progress * 100)}%` }}
                />
              </div>
              <p className="text-muted-foreground text-xs">
                {progress < 1 ? `Uploading… ${Math.round(progress * 100)}%` : "Checking the file…"}
              </p>
            </div>
          )}

          {error && (
            <p className="text-destructive text-sm" role="alert">
              {error}
            </p>
          )}

          <DialogFooter>
            {uploading ? (
              <Button type="button" variant="outline" onClick={() => abortRef.current?.abort()}>
                Cancel upload
              </Button>
            ) : (
              <Button type="button" variant="outline" onClick={() => onOpenChange(false)}>
                Cancel
              </Button>
            )}
            <Button type="submit" disabled={uploading || !file}>
              <Upload />
              {uploading ? "Uploading…" : "Upload"}
            </Button>
          </DialogFooter>
        </form>
      </DialogContent>
    </Dialog>
  );
}

function EffectiveDate({
  id,
  value,
  disabled,
  onChange,
}: {
  id: string;
  value: string;
  disabled: boolean;
  onChange: (value: string) => void;
}) {
  return (
    <div className="flex flex-col gap-2">
      <label htmlFor={id} className="text-sm font-medium">
        Effective from <span className="text-muted-foreground font-normal">(optional)</span>
      </label>
      <Input
        id={id}
        type="date"
        value={value}
        disabled={disabled}
        onChange={(e) => onChange(e.target.value)}
      />
    </div>
  );
}
