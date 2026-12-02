import { Suspense } from "react";

import { SystemStatus, SystemStatusSkeleton } from "@/components/system-status";

export default function OverviewPage() {
  return (
    <div className="mx-auto flex max-w-3xl flex-col gap-6">
      <div className="space-y-1">
        <h1 className="text-2xl font-semibold tracking-tight">Overview</h1>
        <p className="text-muted-foreground text-sm">
          You are signed in. The workspace features in the sidebar are enabled as each phase is
          completed: the Knowledge Hub is open, and the Assistant comes next.
        </p>
      </div>

      <Suspense fallback={<SystemStatusSkeleton />}>
        <SystemStatus />
      </Suspense>
    </div>
  );
}
