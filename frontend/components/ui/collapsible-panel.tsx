import { ChevronDown } from "lucide-react";
import type { ReactNode } from "react";

type CollapsiblePanelProps = {
  title: string;
  description?: string;
  children: ReactNode;
  defaultOpen?: boolean;
  tone?: "default" | "cyan" | "emerald" | "amber";
  actions?: ReactNode;
};

const toneClass = {
  default: "border-slate-700/80 bg-slate-950/30",
  cyan: "border-cyan-500/25 bg-cyan-500/5",
  emerald: "border-emerald-500/25 bg-emerald-500/5",
  amber: "border-amber-500/25 bg-amber-500/5",
};

export function CollapsiblePanel({ title, description, children, defaultOpen = false, tone = "default", actions }: CollapsiblePanelProps) {
  return (
    <details className={`group rounded-lg border ${toneClass[tone]}`} open={defaultOpen}>
      <summary className="flex cursor-pointer list-none items-center justify-between gap-3 px-4 py-3 [&::-webkit-details-marker]:hidden">
        <span className="min-w-0">
          <span className="flex items-center gap-2 text-sm font-semibold text-slate-100">
            <ChevronDown size={16} className="shrink-0 text-slate-500 transition-transform group-open:rotate-180" />
            {title}
          </span>
          {description ? <span className="mt-1 block text-xs leading-relaxed text-slate-500">{description}</span> : null}
        </span>
        {actions ? <span className="shrink-0">{actions}</span> : null}
      </summary>
      <div className="border-t border-inherit px-4 pb-4 pt-3">{children}</div>
    </details>
  );
}
