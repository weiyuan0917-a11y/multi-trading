"use client";

import type { ReactNode } from "react";

export function PageShell({ children, className = "" }: { children: ReactNode; className?: string }) {
  return <div className={`dashboard-shell page-shell ${className}`.trim()}>{children}</div>;
}
