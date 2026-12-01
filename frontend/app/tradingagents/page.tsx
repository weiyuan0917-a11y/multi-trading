"use client";

import { useEffect, useMemo, useRef, useState, type KeyboardEvent } from "react";
import {
  Bot,
  ChevronLeft,
  ChevronRight,
  FilePlus2,
  PanelLeft,
  Send,
  Sparkles,
  Trash2,
} from "lucide-react";

import { localAgentGet as apiGet, localAgentPost as apiPost } from "@/lib/local-agent-api";
import { PageShell } from "@/components/ui/page-shell";
import { ModuleContextBar } from "@/components/ui/module-context-bar";

type AnalyzeTaskStatus = {
  task_id: string;
  status: "pending" | "running" | "done" | "failed" | string;
  created_at?: string | null;
  started_at?: string | null;
  ended_at?: string | null;
  input?: { symbol?: string; market?: string; question?: string };
  error?: string | null;
  progress_pct?: number;
  progress_stage?: string;
  progress_text?: string;
  progress_updated_at?: string | null;
  heartbeat_at?: string | null;
  progress_events?: Array<{ ts?: string; stage?: string; pct?: number; text?: string }>;
  agent_events?: Array<Record<string, any>>;
  agent_statuses?: Record<string, { team?: string; status?: string; updated_at?: string }>;
  latest_report_section?: { section?: string; agent?: string; content?: string; updated_at?: string } | null;
};

type AnalyzeResult = {
  symbol?: string;
  market?: string;
  question?: string;
  available?: boolean;
  action?: string;
  confidence?: number;
  decision_text?: string;
  reason?: string;
  generated_at?: string;
  stage_reports?: Record<string, string>;
  a_share_template?: string | null;
  fundamental_snapshot_v2?: Record<string, any> | null;
  data_diagnostics?: Record<string, any> | null;
  assistant_message_markdown?: string;
  report_markdown?: string;
  tool_trace?: Array<{ name?: string; arguments?: Record<string, any>; status?: string; output?: string; ts?: string }>;
  artifacts?: Array<{ type?: string; data?: any }>;
  pending_action?: { name?: string; arguments?: Record<string, any> } | null;
};

type AnalyzeStartResp = {
  ok?: boolean;
  async_run?: boolean;
  task?: AnalyzeTaskStatus;
  result?: AnalyzeResult;
};

type AnalyzeResultResp = {
  ok?: boolean;
  ready?: boolean;
  task?: AnalyzeTaskStatus;
  result?: AnalyzeResult;
};

type ChatMessage = {
  id: string;
  role: "user" | "assistant";
  content: string;
  createdAt: string;
  taskId?: string;
  taskStatus?: string;
  taskProgress?: AnalyzeTaskStatus;
  result?: AnalyzeResult;
};

type ChatSession = {
  id: string;
  title: string;
  symbol: string;
  market: string;
  createdAt: string;
  updatedAt: string;
  messages: ChatMessage[];
};

type RunningTaskRef = {
  taskId: string;
  sessionId: string;
  messageId: string;
};

const API_BASE = process.env.NEXT_PUBLIC_API_BASE ?? "http://127.0.0.1:8010";
const STORAGE_KEY = "tradingagents_chat_sessions_v1";

const RUNNING_PROCESS_STEPS = ["请求入队", "拉取行情与新闻", "多智能体讨论", "生成最终报告"];
const STAGE_LABELS: Record<string, string> = {
  market_report: "市场分析师",
  sentiment_report: "情绪分析师",
  social_report: "社媒分析师",
  news_report: "新闻分析师",
  fundamentals_report: "基本面分析师",
  bull_researcher_report: "多头研究员",
  bear_researcher_report: "空头研究员",
  debate_summary: "辩论总结",
  risk_manager_report: "风险经理",
  portfolio_manager_report: "组合经理",
  analyst_market: "市场分析师",
  analyst_sentiment: "情绪分析师",
  analyst_news: "新闻分析师",
  analyst_fundamentals: "基本面分析师",
  cn_public_context: "A股公共数据上下文 v2",
};

function uid(prefix: string): string {
  return `${prefix}_${Date.now()}_${Math.random().toString(36).slice(2, 8)}`;
}

function createEmptySession(): ChatSession {
  const now = new Date().toISOString();
  return {
    id: uid("sess"),
    title: "新会话",
    symbol: "",
    market: "",
    createdAt: now,
    updatedAt: now,
    messages: [],
  };
}

function formatElapsedSince(iso?: string | null): string {
  if (!iso) return "-";
  const ts = Date.parse(iso);
  if (!Number.isFinite(ts)) return "-";
  const seconds = Math.max(0, Math.floor((Date.now() - ts) / 1000));
  if (seconds < 60) return `${seconds}s`;
  const minutes = Math.floor(seconds / 60);
  const rest = seconds % 60;
  return `${minutes}m ${rest}s`;
}

function progressPct(task?: AnalyzeTaskStatus | null): number {
  const raw = Number(task?.progress_pct ?? 0);
  if (!Number.isFinite(raw)) return 0;
  return Math.max(0, Math.min(100, Math.round(raw)));
}

function progressTone(task?: AnalyzeTaskStatus | null): string {
  const stage = String(task?.progress_stage || "");
  if (stage === "failed") return "bg-rose-400";
  if (stage === "done") return "bg-emerald-400";
  return "bg-cyan-300";
}

function stageLabel(stage?: string): string {
  const key = String(stage || "queued");
  const labels: Record<string, string> = {
    queued: "任务排队",
    starting: "启动任务",
    routing: "理解问题与选择分析范围",
    research: "TradingAgents 研究中",
    report: "整理研究材料",
    chat: "大模型 Chat 生成回答",
    finalizing: "写入最终结果",
    done: "分析完成",
    failed: "分析失败",
  };
  return labels[key] || key;
}

function eventLabel(ev: { stage?: string; text?: string }): string {
  const text = String(ev.text || "");
  if (text === "task_started") return "任务已启动";
  return stageLabel(ev.stage);
}

function agentStatusTone(status?: string): string {
  const s = String(status || "pending");
  if (s === "completed") return "border-emerald-500/40 bg-emerald-500/10 text-emerald-200";
  if (s === "in_progress") return "border-cyan-500/40 bg-cyan-500/10 text-cyan-200";
  if (s === "error") return "border-rose-500/40 bg-rose-500/10 text-rose-200";
  return "border-slate-600/70 bg-slate-800/50 text-slate-300";
}

function agentEventLabel(ev: Record<string, any>): string {
  const kind = String(ev.kind || "");
  if (kind === "agent_status") return `${ev.agent || "Agent"}: ${ev.status || "-"}`;
  if (kind === "tool_call") return `Tool: ${ev.name || "-"}`;
  if (kind === "message") return `${ev.message_type || "Message"}: ${String(ev.content || "").slice(0, 80)}`;
  if (kind === "report_section") return `${ev.agent || "Agent"} produced ${ev.section || "report"}`;
  if (kind === "stream_fallback") return `Stream fallback: ${ev.message || ""}`;
  if (kind === "stream_start") return "TradingAgents stream started";
  if (kind === "stream_done") return "TradingAgents stream completed";
  return kind || "event";
}

export default function TradingAgentsPage() {
  const [customQuestion, setCustomQuestion] = useState("");
  const [task, setTask] = useState<AnalyzeTaskStatus | null>(null);
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState("");
  const [sessions, setSessions] = useState<ChatSession[]>([]);
  const [activeSessionId, setActiveSessionId] = useState("");
  const [runningTask, setRunningTask] = useState<RunningTaskRef | null>(null);
  const [selectedSessionIds, setSelectedSessionIds] = useState<string[]>([]);
  const [sessionPanelCollapsed, setSessionPanelCollapsed] = useState(false);
  const [confirmationToken, setConfirmationToken] = useState("");
  const chatViewportRef = useRef<HTMLDivElement | null>(null);
  const composerInputRef = useRef<HTMLTextAreaElement | null>(null);

  const activeSession = useMemo(
    () => sessions.find((s) => s.id === activeSessionId) || null,
    [sessions, activeSessionId]
  );
  const running = Boolean(runningTask?.taskId);

  useEffect(() => {
    try {
      const raw = localStorage.getItem(STORAGE_KEY);
      if (!raw) {
        const initial = createEmptySession();
        setSessions([initial]);
        setActiveSessionId(initial.id);
        return;
      }
      const parsed = JSON.parse(raw) as ChatSession[];
      if (!Array.isArray(parsed) || !parsed.length) {
        const initial = createEmptySession();
        setSessions([initial]);
        setActiveSessionId(initial.id);
        return;
      }
      setSessions(parsed);
      setActiveSessionId(parsed[0]?.id || "");
    } catch {
      const initial = createEmptySession();
      setSessions([initial]);
      setActiveSessionId(initial.id);
    }
  }, []);

  useEffect(() => {
    if (!sessions.length) return;
    localStorage.setItem(STORAGE_KEY, JSON.stringify(sessions));
  }, [sessions]);

  useEffect(() => {
    if (!chatViewportRef.current) return;
    chatViewportRef.current.scrollTop = chatViewportRef.current.scrollHeight;
  }, [activeSession?.messages, running]);

  useEffect(() => {
    if (!runningTask?.taskId) return;
    const timer = window.setInterval(async () => {
      try {
        const resp = await apiGet<AnalyzeResultResp>(`/tradingagents/result/${runningTask.taskId}`, {
          timeoutMs: 10000,
          retries: 0,
          cacheTtlMs: 0,
        });
        if (resp?.task) setTask(resp.task);
        if (resp?.task?.status) {
          setSessions((prev) =>
            prev.map((sess) => {
              if (sess.id !== runningTask.sessionId) return sess;
              return {
                ...sess,
                messages: sess.messages.map((msg) =>
                  msg.id === runningTask.messageId
                    ? { ...msg, taskStatus: String(resp.task?.status || ""), taskProgress: resp.task }
                    : msg
                ),
              };
            })
          );
        }
        if (resp?.ready) {
          const doneResult = resp.result || null;
          setSessions((prev) =>
            prev.map((sess) => {
              if (sess.id !== runningTask.sessionId) return sess;
              return {
                ...sess,
                symbol: doneResult?.symbol || sess.symbol,
                market: doneResult?.market || sess.market,
                title: doneResult?.symbol ? `${doneResult.symbol} 会话` : sess.title,
                updatedAt: new Date().toISOString(),
                messages: sess.messages.map((msg) =>
                  msg.id === runningTask.messageId
                    ? {
                        ...msg,
                        content:
                          doneResult?.assistant_message_markdown ||
                          doneResult?.report_markdown ||
                          doneResult?.decision_text ||
                          "暂无输出",
                        taskStatus: String(resp.task?.status || "done"),
                        taskProgress: resp.task || undefined,
                        result: doneResult || undefined,
                      }
                    : msg
                ),
              };
            })
          );
          setRunningTask(null);
          window.clearInterval(timer);
        }
      } catch (e) {
        setError(e instanceof Error ? e.message : String(e));
        setRunningTask(null);
      }
    }, 2000);
    return () => window.clearInterval(timer);
  }, [runningTask]);

  function updateSession(sessionId: string, updater: (session: ChatSession) => ChatSession) {
    setSessions((prev) => prev.map((sess) => (sess.id === sessionId ? updater(sess) : sess)));
  }

  function createNewSession() {
    const newSession = createEmptySession();
    setSessions((prev) => [newSession, ...prev]);
    setActiveSessionId(newSession.id);
    setSelectedSessionIds([]);
    setCustomQuestion("");
  }

  function toggleSessionSelection(sessionId: string) {
    setSelectedSessionIds((prev) =>
      prev.includes(sessionId) ? prev.filter((id) => id !== sessionId) : [...prev, sessionId]
    );
  }

  function selectAllSessions() {
    setSelectedSessionIds(sessions.map((s) => s.id));
  }

  function clearSessionSelection() {
    setSelectedSessionIds([]);
  }

  function deleteSelectedSessions() {
    const selectedSet = new Set(selectedSessionIds);
    if (!selectedSet.size) return;
    const deletingActive = activeSessionId && selectedSet.has(activeSessionId);
    const deletingRunning = runningTask?.sessionId && selectedSet.has(runningTask.sessionId);
    const remaining = sessions.filter((s) => !selectedSet.has(s.id));
    if (!remaining.length) {
      const fallback = createEmptySession();
      setSessions([fallback]);
      setActiveSessionId(fallback.id);
    } else {
      setSessions(remaining);
      if (deletingActive) {
        setActiveSessionId(remaining[0].id);
      }
    }
    if (deletingRunning) {
      setRunningTask(null);
      setTask(null);
    }
    setSelectedSessionIds([]);
  }

  async function startAnalyze() {
    if (!activeSessionId) {
      createNewSession();
      return;
    }
    if (runningTask?.taskId) {
      setError("当前已有任务执行中，请等待完成后再发起新问题。");
      return;
    }
    const baseQuestion = String(customQuestion || "").trim();
    if (!baseQuestion.trim()) {
      setError("请输入你想研究的问题，例如：用日线双均线回测 TSLA 最近 5 年。");
      return;
    }
    const chatHistory = (activeSession?.messages || [])
      .slice(-12)
      .map((m) => ({ role: m.role, content: m.content }))
      .filter((m) => String(m.content || "").trim());

    const userMessage: ChatMessage = {
      id: uid("msg"),
      role: "user",
      content: baseQuestion,
      createdAt: new Date().toISOString(),
    };
    const assistantMessage: ChatMessage = {
      id: uid("msg"),
      role: "assistant",
      content: "任务已提交，正在分析中...",
      createdAt: new Date().toISOString(),
      taskStatus: "pending",
      taskProgress: {
        task_id: "",
        status: "pending",
        progress_pct: 0,
        progress_stage: "queued",
        progress_text: "任务排队中",
        progress_updated_at: new Date().toISOString(),
        heartbeat_at: new Date().toISOString(),
      },
    };
    updateSession(activeSessionId, (session) => ({
      ...session,
      updatedAt: new Date().toISOString(),
      messages: [...session.messages, userMessage, assistantMessage],
    }));

    setSubmitting(true);
    setError("");
    try {
      const resp = await apiPost<AnalyzeStartResp>(
        "/tradingagents/chat",
        {
          symbol: "",
          market: "",
          messages: [...chatHistory, { role: "user", content: baseQuestion }],
          async_run: true,
        },
        { timeoutMs: 15000, retries: 0 }
      );
      const nextTask = resp.task || null;
      setTask(nextTask);
      if (nextTask?.task_id) {
        setRunningTask({ taskId: nextTask.task_id, sessionId: activeSessionId, messageId: assistantMessage.id });
        updateSession(activeSessionId, (session) => ({
          ...session,
          messages: session.messages.map((msg) =>
            msg.id === assistantMessage.id
              ? {
                  ...msg,
                  taskId: nextTask.task_id,
                  taskStatus: String(nextTask.status || "pending"),
                  taskProgress: nextTask,
                }
              : msg
          ),
        }));
      }
      setCustomQuestion("");
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
      updateSession(activeSessionId, (session) => ({
        ...session,
        messages: session.messages.map((msg) =>
          msg.id === assistantMessage.id ? { ...msg, content: `任务提交失败：${String(e)}`, taskStatus: "failed" } : msg
        ),
      }));
    } finally {
      setSubmitting(false);
    }
  }

  async function confirmPendingAction(message: ChatMessage) {
    const pending = message.result?.pending_action;
    if (!pending?.name) return;
    if (!activeSessionId || runningTask?.taskId) return;
    const userMessage: ChatMessage = {
      id: uid("msg"),
      role: "user",
      content: `确认执行 MCP 操作：${pending.name}`,
      createdAt: new Date().toISOString(),
    };
    const assistantMessage: ChatMessage = {
      id: uid("msg"),
      role: "assistant",
      content: "已确认，正在提交操作并等待 MCP 返回...",
      createdAt: new Date().toISOString(),
      taskStatus: "pending",
    };
    const history = [...(activeSession?.messages || []), userMessage]
      .slice(-12)
      .map((item) => ({ role: item.role, content: item.content }));
    updateSession(activeSessionId, (session) => ({
      ...session,
      updatedAt: new Date().toISOString(),
      messages: [...session.messages, userMessage, assistantMessage],
    }));
    setSubmitting(true);
    setError("");
    try {
      const resp = await apiPost<AnalyzeStartResp>(
        "/tradingagents/chat",
        {
          symbol: activeSession?.symbol || "",
          market: activeSession?.market || "",
          messages: history,
          confirmed_tool_call: pending,
          allow_trade: true,
          confirmation_token: confirmationToken || undefined,
          async_run: true,
        },
        { timeoutMs: 15000, retries: 0 }
      );
      const nextTask = resp.task || null;
      if (nextTask?.task_id) {
        setRunningTask({ taskId: nextTask.task_id, sessionId: activeSessionId, messageId: assistantMessage.id });
        updateSession(activeSessionId, (session) => ({
          ...session,
          messages: session.messages.map((item) =>
            item.id === assistantMessage.id
              ? { ...item, taskId: nextTask.task_id, taskStatus: String(nextTask.status || "pending"), taskProgress: nextTask }
              : item
          ),
        }));
      }
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
      updateSession(activeSessionId, (session) => ({
        ...session,
        messages: session.messages.map((item) =>
          item.id === assistantMessage.id ? { ...item, content: `操作提交失败：${String(e)}`, taskStatus: "failed" } : item
        ),
      }));
    } finally {
      setSubmitting(false);
    }
  }

  function download(taskId: string, format: "md" | "json") {
    if (!taskId) return;
    const url = `${API_BASE}/tradingagents/result/${taskId}/download?format=${format}`;
    window.open(url, "_blank", "noopener,noreferrer");
  }

  function handleComposerKeyDown(event: KeyboardEvent<HTMLTextAreaElement>) {
    if ((event.metaKey || event.ctrlKey) && event.key === "Enter") {
      event.preventDefault();
      void startAnalyze();
    }
  }

  function selectSuggestion(prompt: string) {
    setCustomQuestion(prompt);
    window.requestAnimationFrame(() => composerInputRef.current?.focus());
  }

  return (
    <PageShell className="tradingagents-page-shell">
      <ModuleContextBar title="研究与策略" links={[{ href: "/research", label: "股票研究" }, { href: "/backtest", label: "回测中心" }, { href: "/tradingagents", label: "TradingAgents", active: true }, { href: "/agent-strategy-lab", label: "策略实验室" }]} />
      <div className="tradingagents-workspace-head">
        <div className="flex min-w-0 items-center gap-3">
          <div className="tradingagents-brand-mark"><Sparkles size={16} aria-hidden /></div>
          <div className="min-w-0">
            <h1 className="truncate text-[15px] font-semibold text-slate-100">TradingAgents</h1>
            <p className="truncate text-[11px] text-slate-500">Research workspace · MCP tools</p>
          </div>
        </div>
        <div className="flex items-center gap-2">
          <div className="tradingagents-status-pill">
            <span className={`tradingagents-status-dot ${running ? "is-running" : ""}`} />
            {running ? "处理中" : "就绪"}
          </div>
          {activeSession?.symbol ? <div className="hidden text-[11px] text-slate-500 sm:block">{activeSession.symbol}</div> : null}
          <button
            type="button"
            onClick={() => setSessionPanelCollapsed((v) => !v)}
            className="tradingagents-icon-button"
            title={sessionPanelCollapsed ? "展开会话列表" : "隐藏会话列表"}
            aria-label={sessionPanelCollapsed ? "展开会话列表" : "隐藏会话列表"}
          >
            <PanelLeft size={15} aria-hidden />
          </button>
        </div>
      </div>

      <section className={`tradingagents-layout ${sessionPanelCollapsed ? "is-sidebar-collapsed" : ""}`}>
        {!sessionPanelCollapsed ? (
        <aside className="tradingagents-sidebar">
          <div className="mb-3 flex items-center justify-between gap-2">
            <h2 className="text-[11px] font-semibold text-slate-300">会话</h2>
            <div className="flex items-center gap-1">
              <button
                type="button"
                onClick={createNewSession}
                className="tradingagents-icon-button is-small"
                title="新建会话"
                aria-label="新建会话"
              >
                <FilePlus2 size={14} aria-hidden />
              </button>
              <button
                type="button"
                onClick={() => setSessionPanelCollapsed(true)}
                className="tradingagents-icon-button is-small"
                title="折叠会话列表"
                aria-label="折叠会话列表"
              >
                <ChevronLeft size={14} aria-hidden />
              </button>
            </div>
          </div>
          <div className="mb-3 flex items-center gap-1 border-b border-slate-800/80 pb-3">
            <button
              type="button"
              onClick={selectAllSessions}
              disabled={!sessions.length}
              className="tradingagents-sidebar-action"
            >
              全选
            </button>
            <button
              type="button"
              onClick={clearSessionSelection}
              disabled={!selectedSessionIds.length}
              className="tradingagents-sidebar-action"
            >
              取消
            </button>
            <button
              type="button"
              onClick={deleteSelectedSessions}
              disabled={!selectedSessionIds.length}
              className="tradingagents-sidebar-action is-danger"
              title="删除已选会话"
            >
              <Trash2 size={12} aria-hidden />
              {selectedSessionIds.length ? selectedSessionIds.length : ""}
            </button>
          </div>
          <div className="tradingagents-session-list">
            {sessions.map((sess) => {
              const active = sess.id === activeSessionId;
              const selected = selectedSessionIds.includes(sess.id);
              return (
                <button
                  key={sess.id}
                  type="button"
                  onClick={() => setActiveSessionId(sess.id)}
                  className={`tradingagents-session-item ${
                    active
                      ? "is-active"
                      : ""
                  }`}
                >
                  <div className="flex items-start justify-between gap-2">
                    <div className="truncate text-xs font-medium text-slate-100">{sess.title}</div>
                    <input
                      type="checkbox"
                      checked={selected}
                      onChange={(e) => {
                        e.stopPropagation();
                        toggleSessionSelection(sess.id);
                      }}
                      onClick={(e) => e.stopPropagation()}
                      className="mt-0.5 accent-teal-400"
                      aria-label={`选择会话 ${sess.title}`}
                    />
                  </div>
                  <div className="mt-1 text-[10px] text-slate-500">
                    {sess.market ? `${sess.market.toUpperCase()} · ` : ""}{sess.messages.length} 条消息
                  </div>
                </button>
              );
            })}
          </div>
        </aside>
        ) : null}

        <div className="tradingagents-main">
          <div className="flex h-[min(82vh,880px)] min-h-[620px] flex-col">
            <div className="tradingagents-chat-head">
              <div className="min-w-0">
                <div className="truncate text-[13px] font-medium text-slate-200">{activeSession?.title || "新会话"}</div>
                <div className="mt-0.5 text-[10px] text-slate-500">{activeSession?.messages.length || 0} 条消息 · {task?.status || "idle"}</div>
              </div>
              <div className="flex items-center gap-2">
                <button
                  type="button"
                  onClick={() => setSessionPanelCollapsed((v) => !v)}
                  className="tradingagents-icon-button sm:hidden"
                  title={sessionPanelCollapsed ? "展开会话列表" : "隐藏会话列表"}
                  aria-label={sessionPanelCollapsed ? "展开会话列表" : "隐藏会话列表"}
                >
                  {sessionPanelCollapsed ? <ChevronRight size={15} aria-hidden /> : <PanelLeft size={15} aria-hidden />}
                </button>
              </div>
            </div>

            <div
              ref={chatViewportRef}
              className="tradingagents-chat-viewport"
            >
              {!activeSession?.messages?.length ? (
                <div className="tradingagents-empty-state">
                  <div className="tradingagents-empty-icon"><Bot size={22} aria-hidden /></div>
                  <h2 className="mt-4 text-lg font-medium text-slate-200">今天想研究什么？</h2>
                  <div className="mt-5 grid w-full max-w-xl gap-2 sm:grid-cols-2">
                    {["用日线双均线回测 NVDA 最近 5 年", "汇总 TSLA 最近 7 天的新闻催化", "复盘最近 20 笔交易并找出问题", "分析 AAPL 当前趋势和关键价位"].map((prompt) => (
                      <button
                        key={prompt}
                        type="button"
                        onClick={() => {
                          selectSuggestion(prompt);
                        }}
                        className="tradingagents-suggestion"
                      >
                        <Sparkles size={13} aria-hidden />
                        <span>{prompt}</span>
                      </button>
                    ))}
                  </div>
                </div>
              ) : (
                activeSession.messages.map((msg) => (
                  <div key={msg.id} className={`tradingagents-message-row ${msg.role === "user" ? "is-user" : "is-assistant"}`}>
                    {msg.role === "assistant" ? (
                      <div className="tradingagents-message-avatar">
                        <Bot size={14} aria-hidden />
                      </div>
                    ) : null}
                    <div
                      className={`tradingagents-message ${msg.role === "user" ? "is-user" : "is-assistant"}`}
                    >
                      <div className="mb-1 flex items-center justify-between gap-3">
                        <span className="text-[11px] font-medium text-slate-400">{msg.role === "user" ? "你" : "TradingAgents"}</span>
                        {msg.taskStatus && msg.taskStatus !== "-" ? <span className="tradingagents-message-status">{msg.taskStatus}</span> : null}
                      </div>
                      <pre className="max-h-[420px] overflow-auto whitespace-pre-wrap text-[13px] leading-6 text-slate-100">
                        {msg.content}
                      </pre>
                      {msg.role === "assistant" && msg.result?.tool_trace?.length ? (
                        <details className="mt-2 border-t border-cyan-500/20 pt-2">
                          <summary className="cursor-pointer text-xs text-cyan-200">
                            MCP 工具调用（{msg.result.tool_trace.length}）
                          </summary>
                          <div className="mt-2 space-y-1.5">
                            {msg.result.tool_trace.map((trace, idx) => (
                              <div key={`${trace.name || "tool"}-${idx}`} className="rounded border border-slate-700/80 bg-slate-950/60 px-2 py-1.5 text-[11px]">
                                <div className="flex items-center justify-between gap-2">
                                  <span className="font-medium text-cyan-100">{trace.name || "MCP 工具"}</span>
                                  <span className={trace.status === "completed" ? "text-emerald-300" : trace.status === "confirmation_required" ? "text-amber-300" : "text-rose-300"}>
                                    {trace.status || "done"}
                                  </span>
                                </div>
                                {trace.arguments ? (
                                  <pre className="mt-1 max-h-20 overflow-auto whitespace-pre-wrap text-[10px] text-slate-400">
                                    {JSON.stringify(trace.arguments, null, 2)}
                                  </pre>
                                ) : null}
                              </div>
                            ))}
                          </div>
                        </details>
                      ) : null}
                      {msg.role === "assistant" && msg.result?.artifacts?.some((artifact) => artifact.type === "run_backtest") ? (
                        <div className="mt-2 grid gap-2 border-t border-emerald-500/20 pt-2 sm:grid-cols-2">
                          {msg.result.artifacts
                            .filter((artifact) => artifact.type === "run_backtest" && artifact.data)
                            .map((artifact, idx) => {
                              const data = artifact.data as Record<string, any>;
                              const metrics = (data?.收益指标 || {}) as Record<string, any>;
                              const stats = (data?.交易统计 || {}) as Record<string, any>;
                              return (
                                <div key={`backtest-card-${idx}`} className="rounded-lg border border-emerald-500/30 bg-emerald-500/5 p-2.5 text-[11px]">
                                  <div className="font-medium text-emerald-100">{data?.股票代码 || "标的"} · {data?.策略名称 || "策略"}</div>
                                  <div className="mt-1 text-slate-400">{data?.回测区间 || "历史区间"} · K线 {data?.K线周期 || "1d"}</div>
                                  <div className="mt-2 grid grid-cols-2 gap-1.5 text-slate-200">
                                    <span>总收益 {metrics?.总收益率 || "-"}</span>
                                    <span>年化 {metrics?.年化收益率 || "-"}</span>
                                    <span>回撤 {metrics?.最大回撤 || "-"}</span>
                                    <span>夏普 {metrics?.夏普比率 || "-"}</span>
                                    <span>胜率 {stats?.胜率 || "-"}</span>
                                    <span>交易 {stats?.总交易次数 ?? "-"} 次</span>
                                  </div>
                                </div>
                              );
                            })}
                        </div>
                      ) : null}
                      {msg.role === "assistant" && msg.result?.artifacts?.some((artifact) => artifact.type === "compare_strategies" && artifact.data) ? (
                        <div className="mt-2 overflow-hidden rounded-lg border border-teal-500/25 bg-teal-500/5">
                          {msg.result.artifacts
                            .filter((artifact) => artifact.type === "compare_strategies" && artifact.data)
                            .map((artifact, idx) => {
                              const data = artifact.data as Record<string, any>;
                              const rows = Array.isArray(data?.策略对比排名) ? data.策略对比排名 : [];
                              return (
                                <div key={`comparison-card-${idx}`} className="p-2.5 text-[11px]">
                                  <div className="flex flex-wrap items-center justify-between gap-2">
                                    <div className="font-medium text-teal-100">{data?.股票代码 || "标的"} · 多策略对比</div>
                                    <span className="text-slate-500">{data?.K线周期 || "1d"} · {data?.回测区间 || "历史区间"}</span>
                                  </div>
                                  <div className="mt-2 overflow-x-auto">
                                    <table className="w-full min-w-[560px] text-left text-[10px]">
                                      <thead className="text-slate-500">
                                        <tr>
                                          <th className="px-2 py-1 font-medium">策略</th>
                                          <th className="px-2 py-1 font-medium">收益</th>
                                          <th className="px-2 py-1 font-medium">回撤</th>
                                          <th className="px-2 py-1 font-medium">夏普</th>
                                          <th className="px-2 py-1 font-medium">交易</th>
                                        </tr>
                                      </thead>
                                      <tbody>
                                        {rows.map((row: Record<string, any>, rowIdx: number) => (
                                          <tr key={`${row?.策略 || "strategy"}-${rowIdx}`} className="border-t border-slate-800/80 text-slate-300">
                                            <td className="px-2 py-1.5 font-medium text-slate-200">{row?.策略 || "-"}</td>
                                            <td className="px-2 py-1.5">{row?.总收益率 || "-"}</td>
                                            <td className="px-2 py-1.5">{row?.最大回撤 || "-"}</td>
                                            <td className="px-2 py-1.5">{row?.夏普比率 || "-"}</td>
                                            <td className="px-2 py-1.5">{row?.交易次数 ?? "-"}</td>
                                          </tr>
                                        ))}
                                      </tbody>
                                    </table>
                                  </div>
                                </div>
                              );
                            })}
                        </div>
                      ) : null}
                      {msg.role === "assistant" && msg.result?.pending_action ? (
                        <div className="mt-2 rounded-lg border border-amber-500/35 bg-amber-500/5 p-2 text-[11px]">
                          <div className="text-amber-100">这是一项需要确认的 MCP 操作：{msg.result.pending_action.name}</div>
                          <pre className="mt-1 max-h-24 overflow-auto whitespace-pre-wrap text-[10px] text-amber-200/80">
                            {JSON.stringify(msg.result.pending_action.arguments || {}, null, 2)}
                          </pre>
                          <button
                            type="button"
                            onClick={() => confirmPendingAction(msg)}
                            disabled={submitting || running}
                            className="mt-2 rounded-md border border-amber-400/50 bg-amber-500/15 px-2.5 py-1 text-[11px] font-medium text-amber-100 hover:bg-amber-500/25 disabled:opacity-50"
                          >
                            确认执行
                          </button>
                          <input
                            type="password"
                            value={confirmationToken}
                            onChange={(event) => setConfirmationToken(event.target.value)}
                            placeholder="如已配置 L3 token，可在此填写"
                            className="mt-2 block w-full rounded border border-amber-500/25 bg-slate-950/60 px-2 py-1 text-[10px] text-amber-100 outline-none placeholder:text-amber-200/45"
                          />
                        </div>
                      ) : null}
                      {msg.role === "assistant" && msg.taskId && msg.result ? (
                        <>
                          <details className="mt-2 border-t border-slate-600/40 pt-2">
                            <summary className="cursor-pointer text-xs text-cyan-200">分析过程</summary>
                            {Object.entries(msg.result?.stage_reports || {}).filter(([, c]) => String(c || "").trim()).length ? (
                              <div className="mt-2 space-y-1.5">
                                {Object.entries(msg.result?.stage_reports || {})
                                  .filter(([, c]) => String(c || "").trim())
                                  .map(([key, content]) => (
                                    <details key={key} className="pl-2">
                                      <summary className="cursor-pointer text-[11px] text-cyan-300">• {STAGE_LABELS[key] || key}</summary>
                                      <pre className="mt-1 max-h-52 overflow-auto whitespace-pre-wrap text-[11px] leading-5 text-slate-300">
                                        {String(content || "")}
                                      </pre>
                                    </details>
                                  ))}
                              </div>
                            ) : (
                              <div className="mt-2 space-y-1">
                                {RUNNING_PROCESS_STEPS.map((step, idx) => (
                                  <div key={step} className="text-[11px] text-slate-300">
                                    {idx + 1}. {step}
                                  </div>
                                ))}
                              </div>
                            )}
                          </details>
                          <div className="mt-2 flex gap-2">
                            <button
                              type="button"
                              onClick={() => download(msg.taskId || "", "md")}
                              className="rounded-md border border-slate-500/70 bg-slate-800 px-2 py-1 text-xs text-slate-200 hover:bg-slate-700"
                            >
                              下载 Markdown
                            </button>
                            <button
                              type="button"
                              onClick={() => download(msg.taskId || "", "json")}
                              className="rounded-md border border-slate-500/70 bg-slate-800 px-2 py-1 text-xs text-slate-200 hover:bg-slate-700"
                            >
                              下载 JSON
                            </button>
                          </div>
                        </>
                      ) : null}
                      {msg.role === "assistant" && !msg.result && (msg.taskStatus === "pending" || msg.taskStatus === "running") ? (
                        <details className="mt-2 border-t border-slate-600/40 pt-2" open>
                          <summary className="cursor-pointer text-xs text-cyan-200">分析过程（进行中）</summary>
                          <div className="mt-2 rounded-lg border border-cyan-500/20 bg-cyan-500/5 p-2">
                            <div className="mb-1 flex items-center justify-between gap-2 text-[11px]">
                              <span className="font-medium text-cyan-100">
                                {msg.taskProgress?.progress_text || "任务运行中"}
                              </span>
                              <span className="text-cyan-200">{progressPct(msg.taskProgress)}%</span>
                            </div>
                            <div className="h-1.5 overflow-hidden rounded-full bg-slate-800">
                              <div
                                className={`h-full rounded-full transition-all duration-500 ${progressTone(msg.taskProgress)}`}
                                style={{ width: `${progressPct(msg.taskProgress)}%` }}
                              />
                            </div>
                            <div className="mt-2 grid gap-1 text-[11px] text-slate-400 sm:grid-cols-3">
                              <div>阶段：{stageLabel(msg.taskProgress?.progress_stage)}</div>
                              <div>已耗时：{formatElapsedSince(msg.taskProgress?.started_at || msg.createdAt)}</div>
                              <div>心跳：{formatElapsedSince(msg.taskProgress?.heartbeat_at)} 前</div>
                            </div>
                            {msg.taskProgress?.progress_events?.length ? (
                              <div className="mt-2 space-y-1 border-t border-cyan-500/15 pt-2">
                                {msg.taskProgress.progress_events.slice(-8).map((ev, idx) => (
                                  <div key={`${ev.ts || "event"}-${idx}`} className="grid grid-cols-[46px_1fr_auto] gap-2 text-[11px] text-slate-300">
                                    <span className="text-cyan-300">{Number(ev.pct || 0)}%</span>
                                    <span>{eventLabel(ev)}</span>
                                    <span className="text-slate-500">{formatElapsedSince(ev.ts)} 前</span>
                                  </div>
                                ))}
                              </div>
                            ) : null}
                            {msg.taskProgress?.agent_statuses && Object.keys(msg.taskProgress.agent_statuses).length ? (
                              <div className="mt-2 border-t border-cyan-500/15 pt-2">
                                <div className="mb-1 text-[11px] font-medium text-cyan-100">Agent Progress</div>
                                <div className="grid gap-1 sm:grid-cols-2">
                                  {Object.entries(msg.taskProgress.agent_statuses).map(([agent, row]) => (
                                    <div
                                      key={agent}
                                      className={`rounded border px-2 py-1 text-[11px] ${agentStatusTone(row?.status)}`}
                                    >
                                      <div className="font-medium">{agent}</div>
                                      <div className="text-[10px] opacity-80">{row?.team || "-"} · {row?.status || "pending"}</div>
                                    </div>
                                  ))}
                                </div>
                              </div>
                            ) : null}
                            {msg.taskProgress?.agent_events?.length ? (
                              <div className="mt-2 border-t border-cyan-500/15 pt-2">
                                <div className="mb-1 text-[11px] font-medium text-cyan-100">Messages & Tools</div>
                                <div className="max-h-36 space-y-1 overflow-auto">
                                  {msg.taskProgress.agent_events.slice(-10).map((ev, idx) => (
                                    <div key={`${ev.ts || "agent"}-${idx}`} className="grid grid-cols-[1fr_auto] gap-2 text-[11px] text-slate-300">
                                      <span className="truncate">{agentEventLabel(ev)}</span>
                                      <span className="text-slate-500">{formatElapsedSince(ev.ts)} 前</span>
                                    </div>
                                  ))}
                                </div>
                              </div>
                            ) : null}
                            {msg.taskProgress?.latest_report_section?.content ? (
                              <div className="mt-2 border-t border-cyan-500/15 pt-2">
                                <div className="mb-1 text-[11px] font-medium text-cyan-100">
                                  Current Report · {msg.taskProgress.latest_report_section.agent || msg.taskProgress.latest_report_section.section}
                                </div>
                                <pre className="max-h-36 overflow-auto whitespace-pre-wrap rounded bg-slate-950/70 p-2 text-[11px] leading-5 text-slate-300">
                                  {msg.taskProgress.latest_report_section.content}
                                </pre>
                              </div>
                            ) : null}
                            <div className="mt-2 text-[11px] leading-relaxed text-slate-400">
                              当前显示的是任务阶段和心跳状态；模型内部推理不会展开，但你可以据此判断它是否仍在分析。
                            </div>
                          </div>
                        </details>
                      ) : null}
                    </div>
                    {msg.role === "user" ? <div className="tradingagents-message-avatar is-user">你</div> : null}
                  </div>
                ))
              )}
            </div>

            <div className="tradingagents-composer">
              <div className="tradingagents-composer-box">
                <textarea
                  ref={composerInputRef}
                  rows={2}
                  className="tradingagents-composer-input"
                  value={customQuestion}
                  onKeyDown={handleComposerKeyDown}
                  onChange={(e) => setCustomQuestion(e.target.value)}
                  placeholder="描述你想研究的任务，例如回测 TSLA 最近一年、搜索新闻或复盘交易..."
                  aria-label="对话内容"
                />
                <button
                  type="button"
                  onClick={startAnalyze}
                  disabled={submitting || running || !customQuestion.trim()}
                  className="tradingagents-send-button"
                  title="发送"
                  aria-label="发送"
                >
                  <Send size={16} aria-hidden />
                </button>
              </div>
              {error ? (
                <div className="mt-2 rounded-lg border border-rose-500/40 bg-rose-500/10 px-3 py-2 text-sm text-rose-200">{error}</div>
              ) : null}
              {task?.error ? (
                <div className="mt-2 rounded-lg border border-rose-500/40 bg-rose-500/10 px-3 py-2 text-sm text-rose-200">
                  {task.error}
                </div>
              ) : null}
            </div>
          </div>
        </div>
      </section>
    </PageShell>
  );
}
