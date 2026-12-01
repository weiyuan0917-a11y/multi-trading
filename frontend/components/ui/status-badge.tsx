import type { ReactNode } from "react";

type StatusBadgeProps = {
  children: ReactNode;
  tone?: "neutral" | "success" | "warning" | "danger" | "info";
};

const toneClass = {
  neutral: "border-slate-600/70 bg-slate-800/60 text-slate-300",
  success: "border-emerald-400/35 bg-emerald-400/10 text-emerald-200",
  warning: "border-amber-400/35 bg-amber-400/10 text-amber-200",
  danger: "border-rose-400/35 bg-rose-400/10 text-rose-200",
  info: "border-cyan-400/35 bg-cyan-400/10 text-cyan-200",
};

export function StatusBadge({ children, tone = "neutral" }: StatusBadgeProps) {
  return <span className={`inline-flex items-center gap-1.5 rounded-full border px-2.5 py-1 text-xs font-medium ${toneClass[tone]}`}><span className="h-1.5 w-1.5 rounded-full bg-current opacity-80" />{children}</span>;
}
