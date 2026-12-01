"use client";

import { useEffect, useRef, useState } from "react";
import { localAgentGet, localAgentPost } from "@/lib/local-agent-api";

const base = "/auto-trader/pair-research/auth";
const labels = { valid: "已登录", pending: "等待长桥授权", not_found: "未登录", expired: "登录已过期", refresh_pending: "令牌待刷新", decrypt_failed: "本机登录凭证不可读" } as const;
type Auth = { state: keyof typeof labels; verification_url?: string | null; last_login_failed?: boolean };
const options = { retries: 0, timeoutMs: 16000, cacheTtlMs: 0 };

export function LongbridgeAiAuthPanel() {
  const [auth, setAuth] = useState<Auth>();
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [revision, setRevision] = useState(0);
  const mounted = useRef(false);
  useEffect(() => {
    mounted.current = true;
    return () => { mounted.current = false; };
  }, []);
  useEffect(() => {
    let active = true;
    let timer: ReturnType<typeof setTimeout>;
    async function refresh() {
      try {
        const next = await localAgentGet<Auth>(`${base}/status`, options);
        if (!active) return;
        setAuth(next); setError("");
        if (next.state === "pending") timer = setTimeout(refresh, 2000);
      } catch (e) {
        if (active) { setError(e instanceof Error ? e.message : "无法读取登录状态"); setAuth(undefined); }
      }
    }
    void refresh();
    return () => { active = false; clearTimeout(timer); };
  }, [revision]);
  async function start() {
    setBusy(true); setError("");
    try {
      const next = await localAgentPost<Auth>(`${base}/start`, {}, options);
      if (mounted.current) { setAuth(next); setRevision(v => v + 1); }
    } catch (e) {
      if (mounted.current) setError(e instanceof Error ? e.message : "无法发起长桥授权");
    } finally { if (mounted.current) setBusy(false); }
  }
  return <section id="longbridge-ai" aria-labelledby="longbridge-ai-title" className="panel space-y-3 scroll-mt-20">
    <div className="flex flex-wrap items-center gap-3"><h2 id="longbridge-ai-title" className="field-label">LongbridgeAI 授权</h2>
      <span aria-live="polite" className="text-sm text-slate-300">{auth ? labels[auth.state] : error ? "状态未知" : "正在读取状态…"}</span></div>
    <p className="text-xs text-slate-400">用于 ETF 配对研究。请在长桥官方页面登录并确认，本系统不会要求输入长桥密码或令牌。已登录不代表账户已开通 AI 服务。</p>
    <div className="flex flex-wrap items-center gap-3">
      {auth && auth.state !== "pending" && <button type="button" disabled={busy} className="btn-primary" onClick={start}>{busy ? "正在发起…" : auth.state === "valid" ? "重新授权长桥" : "授权长桥 AI"}</button>}
      {auth?.state === "pending" && (auth.verification_url ? <a className="btn-primary" href={auth.verification_url} target="_blank" rel="noreferrer noopener">打开长桥官方授权页 ↗</a> : <span className="text-xs text-slate-400">正在获取官方授权链接…</span>)}
      <button type="button" disabled={busy} className="btn-secondary" onClick={() => setRevision(v => v + 1)}>刷新状态</button>
    </div>
    {auth?.state === "pending" && <p className="text-xs text-slate-400">若浏览器已打开授权页，请直接在那里确认；完成后本页会自动更新。</p>}
    {auth?.last_login_failed && <p role="status" className="text-sm text-amber-200">上次授权未完成或已过期，可重新发起。</p>}
    {error && <p role="alert" className="text-sm text-amber-200">{error}</p>}
  </section>;
}
