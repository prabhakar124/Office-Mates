import type { Metadata } from "next";
import { Suspense } from "react";

import { DocumentsList, ListSkeleton } from "@/components/knowledge/documents-list";

export const metadata: Metadata = { title: "Knowledge Hub" };

export default function KnowledgePage() {
  // The list reads its filters from the URL, which is only known at request time.
  return (
    <Suspense fallback={<ListSkeleton />}>
      <DocumentsList />
    </Suspense>
  );
}
