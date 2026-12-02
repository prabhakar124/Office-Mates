"use client";

import { useParams } from "next/navigation";

import { DetailSkeleton, DocumentDetailView } from "@/components/knowledge/document-detail";
import { useOptionalSession } from "@/lib/auth/session";

/** Reads the document id from /knowledge/[id]; a new id starts with fresh state. */
export function DocumentRoute() {
  const { id } = useParams<{ id: string }>();
  // Prerendering renders pages without a session: show the skeleton until there is one.
  const session = useOptionalSession();
  if (!session) return <DetailSkeleton />;
  return <DocumentDetailView key={id} documentId={id} me={session.me} />;
}
