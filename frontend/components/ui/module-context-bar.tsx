"use client";

import Link from "next/link";
import { ArrowUpRight } from "lucide-react";

type ContextLink = { href: string; label: string; active?: boolean; hint?: string };

export function ModuleContextBar({ title, links }: { title: string; links: ContextLink[] }) {
  return (
    <div className="module-context-bar" aria-label={title}>
      <div className="module-context-title">{title}</div>
      <div className="module-context-links">
        {links.map((link) => (
          <Link key={link.href} href={link.href} className={link.active ? "module-context-link is-active" : "module-context-link"}>
            <span>{link.label}</span>
            {link.hint ? <span className="module-context-hint">{link.hint}</span> : null}
            {link.active ? null : <ArrowUpRight size={13} aria-hidden />}
          </Link>
        ))}
      </div>
    </div>
  );
}
