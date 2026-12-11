import { Suspense } from "react";
import { Nav } from "@/components/nav";
import { TopBar } from "@/components/top-bar";
import { FinanceCalendar } from "@/components/finance-calendar";
import { BackendConnectionBanner } from "@/components/backend-connection-banner";

export function PublicAppShell({ children }: { children: React.ReactNode }) {
  return (
    <div className="app-frame">
      <Nav />
      <main className="min-w-0 flex-1">
        <TopBar />
        <FinanceCalendar />
        <BackendConnectionBanner />
        <Suspense fallback={<div className="p-6 text-sm text-slate-300">正在加载…</div>}>
          {children}
        </Suspense>
      </main>
    </div>
  );
}
