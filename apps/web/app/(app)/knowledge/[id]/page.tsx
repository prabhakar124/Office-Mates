import type { Metadata } from "next";
import { Suspense } from "react";

import { DetailSkeleton } from "@/components/knowledge/document-detail";
import { DocumentRoute } from "@/components/knowledge/document-route";

export const metadata: Metadata = { title: "Document" };

export default function DocumentPage() {
  // The document id is only known at request time.
  return (
    <Suspense fallback={<DetailSkeleton />}>
      <DocumentRoute />
    </Suspense>
  );
}
