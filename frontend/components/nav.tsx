"use client";

import Link from "next/link";
import { usePathname } from "next/navigation";
import clsx from "clsx";
import { useEffect, useState } from "react";
import {
  Activity, Bell, BookOpen, BrainCircuit, ChartNoAxesCombined, ClipboardList,
  FlaskConical, LayoutDashboard, Newspaper, PanelLeftClose, PanelLeftOpen,
  Settings, Signal, Workflow,
} from "lucide-react";

const NAV_ITEMS = [
  { href: "/dashboard", label: "总览", icon: LayoutDashboard },
  { href: "/market", label: "市场分析", icon: ChartNoAxesCombined },
  { href: "/news", label: "新闻信息流", icon: Newspaper },
  { href: "/signals", label: "信号中心", icon: Signal },
  { href: "/backtest", label: "回测中心", icon: Activity },
  { href: "/research", label: "股票研究中心", icon: BookOpen },
  { href: "/research/factor-lab", label: "因子实验室", icon: FlaskConical },
  { href: "/tradingagents", label: "TradingAgents", icon: BrainCircuit },
  { href: "/strategy-plans", label: "期权策略中心", icon: ClipboardList },
  { href: "/auto-trading", label: "自动交易", icon: ChartNoAxesCombined },
  { href: "/trade", label: "交易面板", icon: Activity },
  { href: "/options", label: "期权交易", icon: ChartNoAxesCombined },
  { href: "/workflow", label: "全局工作流", icon: Workflow },
  { href: "/notifications", label: "通知中心", icon: Bell },
  { href: "/setup", label: "系统设置", icon: Settings },
];

function isActive(pathname: string | null, href: string) {
  if (pathname === href) return true;
  if (href === "/auto-trading" && pathname?.startsWith("/auto-trading/")) return true;
  if (href === "/research" && pathname?.startsWith("/research/") && !pathname.startsWith("/research/factor-lab")) return true;
  return href === "/research/factor-lab" && pathname?.startsWith("/research/factor-lab");
}

export function Nav() {
  const pathname = usePathname();
  const [collapsed, setCollapsed] = useState(false);

  useEffect(() => {
    const compact = window.matchMedia("(max-width: 900px)");
    const sync = () => {
      if (compact.matches) {
        setCollapsed(true);
        return;
      }
      try { setCollapsed(localStorage.getItem("lp_console_nav_collapsed") === "1"); }
      catch { setCollapsed(false); }
    };
    sync();
    compact.addEventListener("change", sync);
    return () => compact.removeEventListener("change", sync);
  }, []);

  const toggle = () => setCollapsed((old) => {
    const next = !old;
    try { localStorage.setItem("lp_console_nav_collapsed", next ? "1" : "0"); }
    catch { /* storage can be unavailable in private browsing */ }
    return next;
  });

  return (
    <aside className={clsx(
      "sticky top-5 h-fit shrink-0 overflow-hidden rounded-lg border border-slate-700/60 bg-slate-900/90 p-3 shadow-[0_16px_34px_rgba(1,4,9,0.36)] backdrop-blur-sm transition-[width] duration-300",
      collapsed ? "w-[4.25rem]" : "w-64",
    )}>
      <div className={clsx("mb-3 flex items-center", collapsed ? "flex-col gap-2" : "justify-between gap-2 px-1")}>
        <Link href="/dashboard" className="min-w-0">
          <img
            src={collapsed ? "/brand/multitrading-mark.svg" : "/brand/multitrading-logo.svg"}
            alt={collapsed ? "MultiTrading" : "MultiTrading"}
            className={clsx("shrink-0", collapsed ? "h-9 w-9" : "h-9 w-auto max-w-[11.5rem]")}
          />
        </Link>
        <button
          type="button"
          onClick={toggle}
          title={collapsed ? "展开导航" : "收起导航"}
          aria-label={collapsed ? "展开导航" : "收起导航"}
          aria-expanded={!collapsed}
          className="rounded-md border border-slate-600/80 bg-slate-800/60 p-2 text-slate-300 transition hover:border-teal-300/45 hover:bg-teal-400/10 hover:text-teal-100"
        >
          {collapsed ? <PanelLeftOpen className="h-4 w-4" /> : <PanelLeftClose className="h-4 w-4" />}
        </button>
      </div>
      <nav className="space-y-1">
        {NAV_ITEMS.map(({ href, label, icon: Icon }) => {
          const active = isActive(pathname, href);
          return (
            <Link
              key={href}
              href={href}
              title={label}
              aria-current={active ? "page" : undefined}
              className={clsx(
                "flex items-center gap-3 rounded-md border text-sm transition-all",
                collapsed ? "justify-center px-2 py-2.5" : "px-3 py-2.5",
                active
                  ? "border-teal-300/25 bg-teal-400/10 text-teal-50 shadow-[inset_3px_0_0_rgba(45,212,191,0.9)]"
                  : "border-transparent text-slate-300 hover:border-slate-600/60 hover:bg-teal-400/10 hover:text-slate-100",
              )}
            >
              <Icon className="h-5 w-5 shrink-0" aria-hidden />
              <span className={clsx("min-w-0 flex-1 truncate", collapsed && "sr-only")}>{label}</span>
            </Link>
          );
        })}
      </nav>
    </aside>
  );
}
