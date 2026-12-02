import { Suspense } from "react";

import { AppSidebar } from "@/components/app-sidebar";
import { ThemeToggle } from "@/components/theme-toggle";
import { Separator } from "@/components/ui/separator";
import { SidebarInset, SidebarProvider, SidebarTrigger } from "@/components/ui/sidebar";
import { Skeleton } from "@/components/ui/skeleton";
import { UserMenu } from "@/components/user-menu";
import { SessionGate } from "@/lib/auth/session";

/** Signed-in application shell: nothing inside renders until the session is confirmed. */
export default function AppLayout({ children }: { children: React.ReactNode }) {
  // The gate and the sidebar read the pathname, which on pages with an id in the URL
  // (/knowledge/[id]) is only known at request time: the skeleton is prerendered instead.
  return (
    <Suspense fallback={<ShellSkeleton />}>
      <AppShell>{children}</AppShell>
    </Suspense>
  );
}

function AppShell({ children }: { children: React.ReactNode }) {
  return (
    <SessionGate fallback={<ShellSkeleton />}>
      <SidebarProvider>
        <AppSidebar />
        <SidebarInset>
          <header className="flex h-14 shrink-0 items-center gap-2 border-b px-4">
            <SidebarTrigger className="-ml-1" />
            <Separator orientation="vertical" className="mr-2 h-4" />
            <span className="text-sm font-medium">Office-Mates</span>
            <div className="ml-auto flex items-center gap-1">
              <ThemeToggle />
              <UserMenu />
            </div>
          </header>
          <div className="flex-1 p-4 md:p-6">{children}</div>
        </SidebarInset>
      </SidebarProvider>
    </SessionGate>
  );
}

function ShellSkeleton() {
  return (
    <div className="flex min-h-svh" aria-busy="true" aria-label="Loading">
      <div className="hidden w-64 border-r p-4 md:block">
        <Skeleton className="h-7 w-32" />
      </div>
      <div className="flex-1">
        <div className="flex h-14 items-center border-b px-4">
          <Skeleton className="ml-auto h-7 w-28" />
        </div>
        <div className="mx-auto flex max-w-3xl flex-col gap-4 p-6">
          <Skeleton className="h-8 w-48" />
          <Skeleton className="h-32 w-full" />
        </div>
      </div>
    </div>
  );
}
