"use client";

import Link from "next/link";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { localAgentGet as apiGet, localAgentPost as apiPost } from "@/lib/local-agent-api";
import { PageShell } from "@/components/ui/page-shell";
import { ModuleContextBar } from "@/components/ui/module-context-bar";

type WorkflowStatus = "ready" | "running" | "waiting" | "blocked" | "error" | "unknown";
type Point = { x: number; y: number };

type WorkflowNode = {
  id: string;
  title: string;
  subtitle: string;
  description: string;
  href?: string;
  lane: "lifecycle" | "runtime" | "review" | "sidecar";
  status: WorkflowStatus;
  metric: string;
  detail: string[];
};

type NodeDefinition = Omit<WorkflowNode, "status" | "metric" | "detail">;

type RuntimeModule = {
  id?: string;
  label?: string;
  running?: boolean;
  pid?: number | null;
  updated_at?: string | null;
  last_error?: string | null;
  pending_signals?: number | null;
  executed_signals?: number | null;
  runtime?: Record<string, unknown> | null;
};

type AutoTradingStatus = { modules?: RuntimeModule[]; running_count?: number; any_running?: boolean };
type SignalStatus = { items?: unknown[]; total?: number; count?: number; [key: string]: unknown };
type NotificationStatus = { feishu_push_targets_count?: number; feishu_bots_count?: number; preferences_summary?: Record<string, unknown>; [key: string]: unknown };
type WorkflowStatusPayload = {
  services?: Record<string, unknown>;
  market?: Record<string, unknown>;
  auto_trading?: AutoTradingStatus;
  stock_status?: Record<string, unknown>;
  option_lab?: LabStatus;
  signals?: { pending?: SignalStatus; executed?: SignalStatus };
  notifications?: NotificationStatus;
  lineage?: Record<string, unknown>;
};
type WorkflowEvent = {
  event_id?: string;
  run_id?: string | null;
  occurred_at?: string;
  node_id?: string;
  event_type?: string;
  source?: string;
  strategy_variant?: string | null;
  symbol?: string | null;
  reason?: string | null;
  detail?: Record<string, unknown>;
};
type WorkflowEventsPayload = { items?: WorkflowEvent[]; returned?: number; session_date?: string | null };
type LabStatus = {
  instance?: string;
  last_run?: Record<string, unknown> | null;
  last_approval?: Record<string, unknown> | null;
  deployment?: Record<string, unknown> | null;
  data_quality?: Record<string, unknown> | null;
};

const NODE_WIDTH = 220;
const NODE_HEIGHT = 116;
const CANVAS_SIZE = { width: 1580, height: 840 };
const LAYOUT_KEY = "multitrading-global-workflow-layout-v1";

const NODE_DEFINITIONS: NodeDefinition[] = [
  {
    id: "configuration",
    title: "配置中心",
    subtitle: "账户、券商与风控",
    description: "统一配置账户、券商连接、行情源、L3 授权和全局风控。",
    href: "/setup",
    lane: "lifecycle",
  },
  {
    id: "market-data",
    title: "行情与数据质量",
    subtitle: "行情源、缓存与可用性",
    description: "检查行情供应商、缓存和研究数据是否足够支撑后续流程。",
    href: "/market",
    lane: "lifecycle",
  },
  {
    id: "stock-research",
    title: "股票研究",
    subtitle: "研究快照与数据源",
    description: "股票研究、基本面、新闻和 TradingAgents 数据准备。",
    href: "/research",
    lane: "lifecycle",
  },
  {
    id: "option-research",
    title: "期权研究",
    subtitle: "Strategy Lab",
    description: "期权候选策略、参数矩阵、数据质量和候选验证。",
    href: "/agent-strategy-lab",
    lane: "lifecycle",
  },
  {
    id: "backtest",
    title: "回测与验证",
    subtitle: "矩阵、回放与审批前验证",
    description: "将研究候选放入回测、参数矩阵和历史回放，形成可审计结果。",
    href: "/backtest",
    lane: "lifecycle",
  },
  {
    id: "approval",
    title: "审批与发布",
    subtitle: "版本、差异与部署",
    description: "通过审批后生成运行配置，保留发布版本和运行态匹配信息。",
    href: "/agent-strategy-lab",
    lane: "lifecycle",
  },
  {
    id: "stock-runtime",
    title: "股票自动交易",
    subtitle: "扫描、评分与执行",
    description: "股票 worker 扫描市场、产生信号并进入执行和持仓管理。",
    href: "/auto-trading/stocks",
    lane: "runtime",
  },
  {
    id: "signal-center",
    title: "信号中心",
    subtitle: "信号、评分与状态",
    description: "汇总股票和期权策略信号，展示待确认、已执行和被阻断的状态。",
    href: "/signals",
    lane: "runtime",
  },
  {
    id: "order-execution",
    title: "订单执行",
    subtitle: "选约、下单与成交确认",
    description: "将通过风控的信号转为股票或期权订单，并跟踪提交、成交和未确认状态。",
    href: "/trade",
    lane: "runtime",
  },
  {
    id: "position-management",
    title: "持仓管理",
    subtitle: "止盈、止损与强平",
    description: "管理已成交持仓的退出规则、订单回报和未托管仓位。",
    href: "/options",
    lane: "runtime",
  },
  {
    id: "option-0dte-runtime",
    title: "QQQ 0DTE",
    subtitle: "多策略期权 worker",
    description: "QQQ 0DTE 多策略评分、选约、下单、成交确认和退出。",
    href: "/auto-trading/options-0dte",
    lane: "runtime",
  },
  {
    id: "option-swing-runtime",
    title: "股票期权中长线",
    subtitle: "持仓生命周期",
    description: "股票期权中长线候选、合约筛选和托管仓位管理。",
    href: "/auto-trading/options-swing",
    lane: "runtime",
  },
  {
    id: "monitoring",
    title: "实时监控与风控",
    subtitle: "服务、订单与风险",
    description: "观察 worker、服务心跳、订单回报、持仓和风险阻断。",
    href: "/auto-trading",
    lane: "runtime",
  },
  {
    id: "notification-center",
    title: "通知中心",
    subtitle: "飞书、告警与偏好",
    description: "接收信号、订单、风控和 worker 异常事件；通知故障不会阻断交易主链路。",
    href: "/notifications",
    lane: "sidecar",
  },
  {
    id: "review",
    title: "交易复盘",
    subtitle: "结果反馈到研究",
    description: "将交易结果、决策日志和策略表现反馈到下一轮研究和调参。",
    href: "/signals",
    lane: "review",
  },
];

const DEFAULT_LAYOUT: Record<string, Point> = {
  configuration: { x: 28, y: 52 },
  "market-data": { x: 284, y: 52 },
  "stock-research": { x: 540, y: 22 },
  "option-research": { x: 540, y: 172 },
  backtest: { x: 796, y: 98 },
  approval: { x: 1052, y: 98 },
  "stock-runtime": { x: 28, y: 390 },
  "option-0dte-runtime": { x: 284, y: 390 },
  "option-swing-runtime": { x: 540, y: 390 },
  "signal-center": { x: 796, y: 390 },
  "order-execution": { x: 1052, y: 390 },
  "position-management": { x: 1052, y: 540 },
  monitoring: { x: 796, y: 540 },
  "notification-center": { x: 1308, y: 300 },
  review: { x: 796, y: 690 },
};

const EDGES: Array<[string, string, "main" | "sidecar"]> = [
  ["configuration", "market-data", "main"],
  ["market-data", "stock-research", "main"],
  ["market-data", "option-research", "main"],
  ["stock-research", "backtest", "main"],
  ["option-research", "backtest", "main"],
  ["backtest", "approval", "main"],
  ["approval", "stock-runtime", "main"],
  ["approval", "option-0dte-runtime", "main"],
  ["approval", "option-swing-runtime", "main"],
  ["stock-runtime", "signal-center", "main"],
  ["option-0dte-runtime", "signal-center", "main"],
  ["option-swing-runtime", "signal-center", "main"],
  ["signal-center", "order-execution", "main"],
  ["order-execution", "position-management", "main"],
  ["position-management", "monitoring", "main"],
  ["monitoring", "review", "main"],
  ["review", "stock-research", "main"],
  ["review", "option-research", "main"],
  ["signal-center", "notification-center", "sidecar"],
  ["order-execution", "notification-center", "sidecar"],
  ["monitoring", "notification-center", "sidecar"],
];

function asRecord(value: unknown): Record<string, unknown> {
  return value && typeof value === "object" && !Array.isArray(value) ? (value as Record<string, unknown>) : {};
}

function text(value: unknown, fallback = "-"): string {
  if (value === null || value === undefined || value === "") return fallback;
  return String(value);
}

function formatTime(value: unknown): string {
  const raw = text(value, "");
  if (!raw) return "暂无时间";
  const date = new Date(raw);
  if (!Number.isFinite(date.getTime())) return raw;
  return new Intl.DateTimeFormat("zh-CN", {
    timeZone: "Asia/Shanghai",
    month: "2-digit",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
    hour12: false,
  }).format(date);
}

function statusLabel(status: WorkflowStatus): string {
  return {
    ready: "已就绪",
    running: "运行中",
    waiting: "等待数据",
    blocked: "有阻断",
    error: "异常",
    unknown: "待确认",
  }[status];
}

function statusClass(status: WorkflowStatus): string {
  return {
    ready: "border-emerald-400/45 bg-emerald-400/10 text-emerald-100",
    running: "border-cyan-400/45 bg-cyan-400/10 text-cyan-100",
    waiting: "border-amber-400/45 bg-amber-400/10 text-amber-100",
    blocked: "border-orange-400/45 bg-orange-400/10 text-orange-100",
    error: "border-rose-400/45 bg-rose-400/10 text-rose-100",
    unknown: "border-slate-600 bg-slate-800/80 text-slate-300",
  }[status];
}

function initialLayout(): Record<string, Point> {
  if (typeof window === "undefined") return DEFAULT_LAYOUT;
  try {
    const stored = JSON.parse(window.localStorage.getItem(LAYOUT_KEY) || "null");
    if (!stored || typeof stored !== "object") return DEFAULT_LAYOUT;
    return Object.fromEntries(
      Object.entries(DEFAULT_LAYOUT).map(([id, fallback]) => {
        const candidate = asRecord(stored[id]);
        const x = Number(candidate.x);
        const y = Number(candidate.y);
        return [id, Number.isFinite(x) && Number.isFinite(y) ? { x, y } : fallback];
      }),
    );
  } catch {
    return DEFAULT_LAYOUT;
  }
}

function moduleById(status: AutoTradingStatus | undefined, id: string): RuntimeModule {
  return (status?.modules || []).find((item) => item.id === id) || {};
}

function buildNodes(input: {
  services: Record<string, unknown>;
  marketStatus: Record<string, unknown>;
  autoTrading?: AutoTradingStatus;
  stockStatus: Record<string, unknown>;
  optionLab: LabStatus;
  stockResearch: Record<string, unknown>;
  pendingSignals: SignalStatus;
  executedSignals: SignalStatus;
  notifications: NotificationStatus;
}): WorkflowNode[] {
  const { services, marketStatus, autoTrading, stockStatus, optionLab, stockResearch, pendingSignals, executedSignals, notifications } = input;
  const modules = autoTrading?.modules || [];
  const configured = Object.keys(services).length > 0;
  const market = asRecord(marketStatus.data || marketStatus.status || marketStatus);
  const stockModule = moduleById(autoTrading, "stocks");
  const option0dte = moduleById(autoTrading, "options-0dte");
  const optionSwing = moduleById(autoTrading, "options-swing");
  const labLastRun = asRecord(optionLab.last_run);
  const labDeployment = asRecord(optionLab.deployment);
  const researchSnapshot = asRecord(stockResearch);
  const runningCount = modules.filter((item) => Boolean(item.running)).length;
  const errorCount = modules.filter((item) => Boolean(item.last_error)).length;
  const pendingSignalCount = Array.isArray(pendingSignals.items) ? pendingSignals.items.length : Number(pendingSignals.total || pendingSignals.count || 0);
  const executedSignalCount = Array.isArray(executedSignals.items) ? executedSignals.items.length : Number(executedSignals.total || executedSignals.count || 0);
  const notificationTargets = Number(notifications.feishu_push_targets_count || notifications.feishu_bots_count || 0);
  const moduleNode = (base: NodeDefinition, module: RuntimeModule): WorkflowNode => {
    const running = Boolean(module.running);
    const hasError = Boolean(module.last_error);
    return {
      ...base,
      status: hasError ? "error" : running ? "running" : "waiting",
      metric: running ? `PID ${text(module.pid)}` : "未启动",
      detail: [
        `运行状态：${running ? "运行中" : "未运行"}`,
        `最近更新：${formatTime(module.updated_at)}`,
        `待处理信号：${text(module.pending_signals, "0")}`,
        `已执行信号：${text(module.executed_signals, "0")}`,
        ...(hasError ? [`最近错误：${text(module.last_error)}`] : []),
      ],
    };
  };
  return NODE_DEFINITIONS.map((base) => {
    if (base.id === "configuration") {
      return { ...base, status: configured ? "ready" : "unknown", metric: configured ? "状态接口可用" : "等待本地 Agent", detail: [`服务状态更新时间：${formatTime(services.updated_at)}`, `可读取服务项：${Object.keys(services).length}`] };
    }
    if (base.id === "market-data") {
      const available = market.available ?? market.ok ?? services.market_data_available;
      return { ...base, status: available === false ? "blocked" : available === true ? "ready" : "unknown", metric: available === true ? "数据可用" : available === false ? "数据不可用" : "状态待确认", detail: [`行情状态：${text(available === true ? "可用" : available === false ? "不可用" : "未返回")}`, `服务更新时间：${formatTime(services.updated_at)}`] };
    }
    if (base.id === "stock-research") {
      const ready = Boolean(researchSnapshot.has_snapshot || researchSnapshot.ready);
      return { ...base, status: ready ? "ready" : "waiting", metric: ready ? `快照 ${formatTime(researchSnapshot.generated_at)}` : "暂无最新快照", detail: [`数据快照：${ready ? "已生成" : "未生成"}`, `市场：${text(researchSnapshot.market)}`, `数据源：${text(asRecord(researchSnapshot.data_providers).primary)}`] };
    }
    if (base.id === "option-research") {
      const quality = asRecord(optionLab.data_quality);
      const ready = Boolean(optionLab.last_run || quality.ready || quality.data_available);
      return { ...base, status: ready ? "ready" : "waiting", metric: optionLab.last_run ? `最近运行 ${formatTime(labLastRun.created_at || labLastRun.completed_at)}` : "等待研究运行", detail: [`数据质量：${text(quality.status || (ready ? "可用" : "待检查"))}`, `最近候选：${text(labLastRun.candidate_count || labLastRun.total_candidates, "暂无")}`, `实例：${text(optionLab.instance, "0dte")}`] };
    }
    if (base.id === "backtest") {
      const ready = Boolean(labLastRun || stockResearch.last_run || stockResearch.generated_at);
      return { ...base, status: ready ? "ready" : "waiting", metric: ready ? "已有验证结果" : "暂无验证结果", detail: [`期权验证：${labLastRun ? "有最近运行" : "暂无"}`, `股票研究：${text(stockResearch.version, "暂无版本")}`, `最近运行：${formatTime(labLastRun.created_at || stockResearch.generated_at)}`] };
    }
    if (base.id === "approval") {
      const approved = Boolean(optionLab.last_approval);
      const deploymentState = text(labDeployment.state || labDeployment.status, "未发布");
      return { ...base, status: approved ? "ready" : "waiting", metric: approved ? `已审批 · ${deploymentState}` : "尚未审批", detail: [`最近审批：${formatTime(asRecord(optionLab.last_approval).approved_at)}`, `发布状态：${deploymentState}`, `运行版本匹配：${text(labDeployment.version_match, "未确认")}`] };
    }
    if (base.id === "stock-runtime") return moduleNode(base, stockModule);
    if (base.id === "option-0dte-runtime") return moduleNode(base, option0dte);
    if (base.id === "option-swing-runtime") return moduleNode(base, optionSwing);
    if (base.id === "signal-center") return {
      ...base,
      status: pendingSignalCount > 0 ? "running" : runningCount > 0 ? "ready" : "waiting",
      metric: `${pendingSignalCount} 待处理 · ${executedSignalCount} 已执行`,
      detail: [
        `待处理信号：${pendingSignalCount}`,
        `已执行信号：${executedSignalCount}`,
        `股票信号接口：${pendingSignals.items || pendingSignals.total || pendingSignals.count !== undefined ? "可用" : "未返回"}`,
        "QQQ 0DTE 的实时评分详情仍在对应期权 worker 页面查看",
      ],
    };
    if (base.id === "order-execution") return {
      ...base,
      status: runningCount > 0 ? "running" : pendingSignalCount > 0 ? "waiting" : "unknown",
      metric: pendingSignalCount > 0 ? `${pendingSignalCount} 个信号等待执行` : "暂无待执行信号",
      detail: [
        `运行中模块：${runningCount}`,
        `待执行股票信号：${pendingSignalCount}`,
        "期权下单与成交确认由对应 live worker 负责",
        "此节点只读汇总，不会触发下单",
      ],
    };
    if (base.id === "position-management") {
      const positions = modules.reduce((sum, item) => {
        const runtime = asRecord(item.runtime);
        const inner = asRecord(runtime.runtime);
        const rows = inner.managed_positions || runtime.managed_positions || inner.open_positions;
        return sum + (Array.isArray(rows) ? rows.length : 0);
      }, 0);
      return {
        ...base,
        status: positions > 0 ? "running" : runningCount > 0 ? "ready" : "waiting",
        metric: positions > 0 ? `${positions} 个托管持仓` : "暂无托管持仓",
        detail: [`托管持仓：${positions}`, `运行中模块：${runningCount}`, "止盈、止损、强平和订单回报在子模块中继续展开"],
      };
    }
    if (base.id === "monitoring") return { ...base, status: errorCount > 0 ? "error" : runningCount > 0 ? "running" : "waiting", metric: `${runningCount} 个模块运行`, detail: [`自动交易模块：${modules.length}`, `运行中：${runningCount}`, `错误模块：${errorCount}`, `服务更新时间：${formatTime(services.updated_at)}`] };
    if (base.id === "notification-center") return {
      ...base,
      status: notificationTargets > 0 ? "ready" : "blocked",
      metric: notificationTargets > 0 ? `${notificationTargets} 个推送目标` : "未配置推送目标",
      detail: [
        `飞书推送目标：${notificationTargets}`,
        `应用已配置：${text(notifications.feishu_app_configured, "未确认")}`,
        `定时报告：${text(asRecord(notifications.preferences_summary).scheduled_market_report, "未确认")}`,
        "通知是旁路事件，不会阻断信号和订单主流程",
      ],
    };
    return { ...base, status: runningCount > 0 ? "ready" : "waiting", metric: runningCount > 0 ? "等待交易结果" : "等待运行数据", detail: ["复盘入口已就绪", "交易结果可从信号中心和各领域页面继续查看", "后续可接入按交易回放的节点事件"] };
  });
}

function edgePath(from: Point, to: Point): string {
  const x1 = from.x + NODE_WIDTH;
  const y1 = from.y + NODE_HEIGHT / 2;
  const x2 = to.x;
  const y2 = to.y + NODE_HEIGHT / 2;
  const mid = (x1 + x2) / 2;
  return `M ${x1} ${y1} C ${mid} ${y1}, ${mid} ${y2}, ${x2} ${y2}`;
}

export default function GlobalWorkflowPage() {
  const [layout, setLayout] = useState<Record<string, Point>>(initialLayout);
  const [nodes, setNodes] = useState<WorkflowNode[]>(() => buildNodes({ services: {}, marketStatus: {}, stockStatus: {}, optionLab: {}, stockResearch: {}, pendingSignals: {}, executedSignals: {}, notifications: {} }));
  const [selectedId, setSelectedId] = useState("configuration");
  const [draggingId, setDraggingId] = useState<string | null>(null);
  const [loading, setLoading] = useState(true);
  const [refreshing, setRefreshing] = useState(false);
  const [lastUpdated, setLastUpdated] = useState("");
  const [loadError, setLoadError] = useState("");
  const [visibleLayers, setVisibleLayers] = useState({ lifecycle: true, runtime: true, sidecar: true });
  const [events, setEvents] = useState<WorkflowEvent[]>([]);
  const [replayDate, setReplayDate] = useState("");
  const [selectedEventId, setSelectedEventId] = useState("");
  const [replaying, setReplaying] = useState(false);
  const [lineage, setLineage] = useState<Record<string, unknown>>({});
  const [draftText, setDraftText] = useState("{}");
  const [draftResult, setDraftResult] = useState<Record<string, unknown> | null>(null);
  const [draftBusy, setDraftBusy] = useState(false);
  const draftInitializedRef = useRef(false);

  const refresh = useCallback(async () => {
    setRefreshing(true);
    setLoadError("");
    const [statusResult, eventsResult] = await Promise.allSettled([
      apiGet<WorkflowStatusPayload>("/workflow/status", { timeoutMs: 20000, retries: 0, cacheTtlMs: 0 }),
      apiGet<WorkflowEventsPayload>(`/workflow/events?limit=120${replayDate ? `&session_date=${encodeURIComponent(replayDate)}` : ""}`, { timeoutMs: 20000, retries: 0, cacheTtlMs: 0 }),
    ]);
    if (statusResult.status === "fulfilled") {
      const status = statusResult.value;
      setLineage(status.lineage || {});
      const qqqLineage = asRecord(status.lineage?.qqq_0dte);
      const currentStrategyConfig = asRecord(qqqLineage.strategy_config);
      if (Object.keys(currentStrategyConfig).length > 0 && !draftInitializedRef.current) {
        setDraftText(JSON.stringify(currentStrategyConfig, null, 2));
        draftInitializedRef.current = true;
      }
      setNodes(buildNodes({
        services: status.services || {},
        marketStatus: status.market || {},
        autoTrading: status.auto_trading || {},
        stockStatus: status.stock_status || {},
        optionLab: status.option_lab || {},
        stockResearch: asRecord(status.stock_status?.research),
        pendingSignals: status.signals?.pending || {},
        executedSignals: status.signals?.executed || {},
        notifications: status.notifications || {},
      }));
    }
    if (eventsResult.status === "fulfilled") setEvents(eventsResult.value.items || []);
    const failed = [statusResult, eventsResult].filter((item) => item.status === "rejected").length;
    if (failed === 2) setLoadError("暂时无法读取本地 Agent 状态，请确认后端已启动。");
    else if (failed > 0) setLoadError("部分工作流状态暂时不可用，页面已显示可读取内容。");
    setLastUpdated(new Date().toISOString());
    setLoading(false);
    setRefreshing(false);
  }, [replayDate]);

  useEffect(() => {
    void refresh();
    const timer = window.setInterval(() => {
      if (!document.hidden) void refresh();
    }, 30_000);
    return () => window.clearInterval(timer);
  }, [refresh]);

  useEffect(() => {
    try {
      window.localStorage.setItem(LAYOUT_KEY, JSON.stringify(layout));
    } catch {
      // Layout persistence is optional.
    }
  }, [layout]);

  useEffect(() => {
    if (!replaying || events.length === 0) return;
    const ordered = [...events].reverse();
    let index = 0;
    setSelectedEventId(String(ordered[0]?.event_id || ""));
    if (ordered[0]?.node_id) setSelectedId(ordered[0].node_id);
    const timer = window.setInterval(() => {
      index += 1;
      const current = ordered[index];
      if (!current) {
        setReplaying(false);
        return;
      }
      setSelectedEventId(String(current.event_id || ""));
      if (current.node_id) setSelectedId(current.node_id);
    }, 900);
    return () => window.clearInterval(timer);
  }, [replaying, events]);

  const selected = useMemo(() => nodes.find((node) => node.id === selectedId) || nodes[0], [nodes, selectedId]);
  const visibleNodeIds = useMemo(
    () => new Set(nodes.filter((node) => (node.lane === "review" ? visibleLayers.lifecycle : visibleLayers[node.lane])).map((node) => node.id)),
    [nodes, visibleLayers],
  );

  function moveNode(id: string, event: React.DragEvent<HTMLDivElement>) {
    const canvas = event.currentTarget.parentElement?.getBoundingClientRect();
    if (!canvas) return;
    const nextX = Math.max(8, Math.min(CANVAS_SIZE.width - NODE_WIDTH - 8, event.clientX - canvas.left - NODE_WIDTH / 2));
    const nextY = Math.max(8, Math.min(CANVAS_SIZE.height - NODE_HEIGHT - 8, event.clientY - canvas.top - 20));
    setLayout((current) => ({ ...current, [id]: { x: Math.round(nextX), y: Math.round(nextY) } }));
  }

  function resetLayout() {
    setLayout(DEFAULT_LAYOUT);
  }

  const readyCount = nodes.filter((node) => node.status === "ready" || node.status === "running").length;
  const warningCount = nodes.filter((node) => node.status === "blocked" || node.status === "error").length;
  const selectedEvent = events.find((event) => String(event.event_id || "") === selectedEventId);

  async function validateDraft(preview: boolean) {
    setDraftBusy(true);
    setDraftResult(null);
    try {
      const strategyConfig = JSON.parse(draftText);
      const endpoint = preview ? "/workflow/drafts/preview" : "/workflow/drafts/validate";
      const payload = await apiPost<Record<string, unknown>>(endpoint, preview ? { scope: "qqq_0dte", strategy_config: strategyConfig } : { strategy_config: strategyConfig }, { timeoutMs: 15000, retries: 0 });
      setDraftResult(payload);
    } catch (error) {
      setDraftResult({ ok: false, error: error instanceof Error ? error.message : String(error) });
    } finally {
      setDraftBusy(false);
    }
  }

  return (
    <PageShell>
      <ModuleContextBar title="信息与信号" links={[{ href: "/news", label: "新闻信息流" }, { href: "/research", label: "研究中心" }, { href: "/signals", label: "信号中心" }, { href: "/workflow", label: "工作流", active: true }, { href: "/auto-trading/operations", label: "交易运营" }]} />
      <div className="panel border-cyan-500/20 bg-slate-900/95">
        <div className="flex flex-col gap-4 lg:flex-row lg:items-end lg:justify-between">
          <div>
            <div className="text-xs uppercase tracking-[0.18em] text-cyan-300/80">MultiTrading Workflow</div>
            <h1 className="mt-1 text-3xl font-bold tracking-tight text-white">全局工作流</h1>
            <p className="mt-2 max-w-3xl text-sm leading-6 text-slate-300">从配置、研究、回测、审批到股票和期权自动交易的统一状态视图。当前版本只读，不改变任何运行配置和交易逻辑。</p>
          </div>
          <div className="flex flex-wrap items-center gap-2 text-xs">
            <span className="rounded-full border border-emerald-400/35 bg-emerald-400/10 px-3 py-1 text-emerald-100">{readyCount}/{nodes.length} 节点可用</span>
            {warningCount > 0 ? <span className="rounded-full border border-rose-400/35 bg-rose-400/10 px-3 py-1 text-rose-100">{warningCount} 个异常</span> : <span className="rounded-full border border-slate-600 bg-slate-800/80 px-3 py-1 text-slate-300">无阻断</span>}
            <span className="text-slate-500">更新 {formatTime(lastUpdated)}</span>
            <button type="button" className="btn-secondary px-3 py-1.5 text-xs" onClick={() => void refresh()} disabled={refreshing}>{refreshing ? "刷新中…" : "刷新状态"}</button>
          </div>
        </div>
        {loadError ? <div className="mt-3 rounded-md border border-amber-400/30 bg-amber-400/10 px-3 py-2 text-xs text-amber-100">{loadError}</div> : null}
      </div>

      <div className="panel overflow-hidden">
        <div className="mb-3 flex flex-col gap-2 sm:flex-row sm:items-center sm:justify-between">
          <div>
            <h2 className="text-lg font-semibold text-slate-100">生命周期地图</h2>
            <p className="mt-1 text-xs text-slate-500">节点可以拖动，布局只保存在当前浏览器；点击节点查看状态和跳转入口。旁路节点不会阻断主流程。</p>
          </div>
          <div className="flex flex-wrap items-center gap-2">
            {([
              ["lifecycle", "生命周期"],
              ["runtime", "运行监控"],
              ["sidecar", "消息告警"],
            ] as const).map(([key, label]) => (
              <label key={key} className="flex cursor-pointer items-center gap-1.5 rounded-md border border-slate-700 bg-slate-950/45 px-2 py-1.5 text-[11px] text-slate-300">
                <input type="checkbox" className="h-3.5 w-3.5 accent-cyan-400" checked={visibleLayers[key]} onChange={(event) => setVisibleLayers((current) => ({ ...current, [key]: event.target.checked }))} />
                {label}
              </label>
            ))}
            <button type="button" className="btn-secondary w-fit px-3 py-1.5 text-xs" onClick={resetLayout}>恢复默认布局</button>
          </div>
        </div>
        <div className="overflow-x-auto rounded-lg border border-slate-700/70 bg-slate-950/65">
          <div className="relative" style={{ width: CANVAS_SIZE.width, height: CANVAS_SIZE.height }}>
            <div className="pointer-events-none absolute inset-0 opacity-30" style={{ backgroundImage: "linear-gradient(rgba(71,85,105,.22) 1px, transparent 1px), linear-gradient(90deg, rgba(71,85,105,.22) 1px, transparent 1px)", backgroundSize: "32px 32px" }} />
            <div className="pointer-events-none absolute left-3 top-3 text-[10px] uppercase tracking-[0.2em] text-slate-600">research & release</div>
            <div className="pointer-events-none absolute left-3 top-[335px] text-[10px] uppercase tracking-[0.2em] text-slate-600">runtime & feedback</div>
            <svg className="pointer-events-none absolute inset-0 h-full w-full" viewBox={`0 0 ${CANVAS_SIZE.width} ${CANVAS_SIZE.height}`} fill="none" aria-hidden>
              <defs><marker id="workflow-arrow" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="5" markerHeight="5" orient="auto-start-reverse"><path d="M 0 0 L 10 5 L 0 10 z" fill="#64748b" /></marker></defs>
              {EDGES.map(([from, to, kind]) => {
                if (!visibleNodeIds.has(from) || !visibleNodeIds.has(to)) return null;
                const start = layout[from];
                const end = layout[to];
                if (!start || !end) return null;
                return <path key={`${from}-${to}`} d={edgePath(start, end)} stroke={kind === "sidecar" ? "#f59e0b" : "#475569"} strokeWidth={kind === "sidecar" ? "1.25" : "1.5"} strokeDasharray={kind === "sidecar" ? "3 6" : "5 5"} markerEnd="url(#workflow-arrow)" opacity={kind === "sidecar" ? ".6" : ".7"} />;
              })}
            </svg>
            {nodes.filter((node) => visibleNodeIds.has(node.id)).map((node) => {
              const position = layout[node.id] || DEFAULT_LAYOUT[node.id];
              const isSelected = node.id === selectedId;
              return (
                <div
                  key={node.id}
                  draggable
                  onDragStart={() => setDraggingId(node.id)}
                  onDragEnd={(event) => { moveNode(node.id, event); setDraggingId(null); }}
                  onClick={() => setSelectedId(node.id)}
                  className={`absolute cursor-grab select-none rounded-lg border p-3 shadow-lg transition active:cursor-grabbing ${isSelected ? "border-cyan-300/80 bg-cyan-950/65 shadow-cyan-900/30" : node.lane === "sidecar" ? "border-amber-500/45 bg-amber-950/25 hover:border-amber-400/70" : "border-slate-700 bg-slate-900/95 hover:border-slate-500"} ${draggingId === node.id ? "opacity-75" : ""}`}
                  style={{ left: position.x, top: position.y, width: NODE_WIDTH, minHeight: NODE_HEIGHT }}
                  title="拖动调整布局，点击查看详情"
                >
                  <div className="flex items-start justify-between gap-2">
                    <div className="min-w-0"><div className="truncate text-sm font-semibold text-slate-100">{node.title}</div><div className="mt-0.5 truncate text-[10px] text-slate-500">{node.subtitle}</div></div>
                    <span className={`shrink-0 rounded-full border px-1.5 py-0.5 text-[10px] ${statusClass(node.status)}`}>{statusLabel(node.status)}</span>
                  </div>
                  <div className="mt-3 truncate text-xs text-cyan-100/85">{node.metric}</div>
                  <div className="mt-1 line-clamp-2 text-[10px] leading-4 text-slate-500">{node.description}</div>
                </div>
              );
            })}
          </div>
        </div>
      </div>

      <div className="grid gap-4 lg:grid-cols-[minmax(0,1fr)_340px]">
        <div className="panel">
          <div className="mb-3 flex items-center justify-between gap-2"><h2 className="text-lg font-semibold text-slate-100">领域子工作流</h2><span className="text-xs text-slate-500">点击进入模块</span></div>
          <div className="grid gap-2 sm:grid-cols-2 xl:grid-cols-3">
            {nodes.filter((node) => node.lane !== "lifecycle").map((node) => (
              <button key={node.id} type="button" onClick={() => setSelectedId(node.id)} className={`rounded-md border p-3 text-left transition ${selectedId === node.id ? "border-cyan-400/60 bg-cyan-400/10" : "border-slate-700 bg-slate-950/35 hover:border-slate-500"}`}>
                <div className="flex items-center justify-between gap-2"><span className="text-sm font-medium text-slate-100">{node.title}</span><span className={`rounded-full border px-1.5 py-0.5 text-[10px] ${statusClass(node.status)}`}>{statusLabel(node.status)}</span></div>
                <div className="mt-1 text-xs text-slate-500">{node.subtitle}</div>
                <div className="mt-2 text-xs text-cyan-100/80">{node.metric}</div>
              </button>
            ))}
          </div>
        </div>

        <aside className="panel border-cyan-500/20 bg-slate-900/95">
          {selected ? (
            <>
              <div className="flex items-start justify-between gap-3"><div><div className="text-xs uppercase tracking-[0.16em] text-cyan-300/80">Node detail</div><h2 className="mt-1 text-xl font-semibold text-slate-100">{selected.title}</h2><div className="mt-1 text-xs text-slate-500">{selected.subtitle}</div></div><span className={`rounded-full border px-2 py-1 text-xs ${statusClass(selected.status)}`}>{statusLabel(selected.status)}</span></div>
              <p className="mt-4 text-sm leading-6 text-slate-300">{selected.description}</p>
              <div className="mt-4 rounded-md border border-slate-700 bg-slate-950/45 p-3"><div className="text-xs text-slate-500">当前摘要</div><div className="mt-1 text-sm text-cyan-100">{selected.metric}</div></div>
              <div className="mt-4"><div className="text-xs font-medium text-slate-400">状态详情</div><ul className="mt-2 space-y-2 text-xs leading-5 text-slate-300">{selected.detail.map((item) => <li key={item} className="border-l-2 border-slate-700 pl-2">{item}</li>)}</ul></div>
              {selected.href ? <Link href={selected.href} className="btn-primary mt-5 inline-flex w-full justify-center px-3 py-2 text-sm">进入{selected.title}</Link> : null}
            </>
          ) : <div className="text-sm text-slate-500">选择一个节点查看详情。</div>}
        </aside>
      </div>

      <div className="grid gap-4 lg:grid-cols-[minmax(0,1fr)_340px]">
        <section className="panel">
          <div className="flex flex-col gap-3 sm:flex-row sm:items-end sm:justify-between">
            <div>
              <h2 className="text-lg font-semibold text-slate-100">节点事件时间线</h2>
              <p className="mt-1 text-xs text-slate-500">来源于现有信号、决策尾和执行账本；选择日期可以查看历史事件，回放只改变当前高亮节点。</p>
            </div>
            <div className="flex flex-wrap items-center gap-2">
              <input type="date" className="input-base text-xs" value={replayDate} onChange={(event) => { setReplayDate(event.target.value); setReplaying(false); }} />
              <button type="button" className="btn-secondary px-3 py-1.5 text-xs" onClick={() => { setReplayDate(""); setReplaying(false); void refresh(); }}>最近事件</button>
              <button type="button" className="btn-primary px-3 py-1.5 text-xs" disabled={!events.length} onClick={() => setReplaying((current) => !current)}>{replaying ? "停止回放" : "回放事件"}</button>
            </div>
          </div>
          <div className="mt-4 max-h-[360px] space-y-2 overflow-auto pr-1">
            {events.length === 0 ? <div className="rounded-md border border-slate-700 bg-slate-950/35 p-4 text-sm text-slate-500">当前没有可回放事件。</div> : events.map((event) => {
              const active = String(event.event_id || "") === selectedEventId;
              return (
                <button key={String(event.event_id || `${event.occurred_at}-${event.node_id}`)} type="button" onClick={() => { setSelectedEventId(String(event.event_id || "")); if (event.node_id) setSelectedId(event.node_id); }} className={`w-full rounded-md border p-3 text-left transition ${active ? "border-cyan-400/60 bg-cyan-400/10" : "border-slate-700 bg-slate-950/35 hover:border-slate-500"}`}>
                  <div className="flex flex-wrap items-center justify-between gap-2"><span className="text-xs font-medium text-cyan-100">{formatTime(event.occurred_at)}</span><span className="text-[10px] text-slate-500">{text(event.source, "workflow")}</span></div>
                  <div className="mt-1 flex flex-wrap items-center gap-2"><span className="text-sm text-slate-100">{text(event.node_id)}</span><span className="rounded-full border border-slate-600 px-1.5 py-0.5 text-[10px] text-slate-300">{text(event.event_type, "event")}</span>{event.strategy_variant ? <span className="font-mono text-[10px] text-violet-200">{event.strategy_variant}</span> : null}</div>
                  <div className="mt-1 truncate text-xs text-slate-500">{text(event.reason, event.symbol || "无额外原因")}</div>
                </button>
              );
            })}
          </div>
        </section>
        <aside className="panel border-violet-500/20 bg-violet-950/10">
          <div className="text-xs uppercase tracking-[0.16em] text-violet-200/80">Event detail</div>
          {selectedEvent ? (
            <>
              <h2 className="mt-1 text-lg font-semibold text-slate-100">{text(selectedEvent.node_id)}</h2>
              <div className="mt-1 text-xs text-slate-500">{formatTime(selectedEvent.occurred_at)} · {text(selectedEvent.event_type)}</div>
              <div className="mt-4 space-y-2 text-xs text-slate-300"><div>来源：{text(selectedEvent.source)}</div><div>策略：{text(selectedEvent.strategy_variant, "公共流程")}</div><div>标的：{text(selectedEvent.symbol)}</div><div>原因：{text(selectedEvent.reason)}</div></div>
              <pre className="mt-4 max-h-52 overflow-auto rounded-md border border-slate-700 bg-slate-950/60 p-2 text-[10px] leading-4 text-slate-400">{JSON.stringify(selectedEvent.detail || {}, null, 2)}</pre>
            </>
          ) : <div className="mt-4 text-sm text-slate-500">选择一条事件查看原始详情。</div>}
        </aside>
      </div>

      <div className="grid gap-4 lg:grid-cols-2">
        <section className="panel">
          <div className="flex items-center justify-between gap-2"><div><h2 className="text-lg font-semibold text-slate-100">配置版本与交易血缘</h2><p className="mt-1 text-xs text-slate-500">查看当前运行配置摘要和发布关联，不显示敏感凭证。</p></div><Link href="/agent-strategy-lab" className="text-xs text-cyan-300 hover:text-cyan-100">查看审批记录</Link></div>
          <div className="mt-4 space-y-3">
            {Object.entries(lineage).map(([scope, raw]) => {
              const item = asRecord(raw);
              return <div key={scope} className="rounded-md border border-slate-700 bg-slate-950/35 p-3"><div className="flex items-center justify-between gap-2"><span className="text-sm font-medium text-slate-100">{scope === "qqq_0dte" ? "QQQ 0DTE" : "股票自动交易"}</span><span className="font-mono text-[10px] text-cyan-200">{text(item.config_hash)}</span></div><div className="mt-2 grid gap-1 text-xs text-slate-400 sm:grid-cols-2"><span>策略：{text(item.strategy_variant)}</span><span>发布：{text(item.deployment_state, "未发布")}</span><span>候选顺序：{text(item.multi_strategy_variants, "-")}</span><span>运行版本：{text(item.runtime_release_id, "未确认")}</span></div></div>;
            })}
            {!Object.keys(lineage).length ? <div className="text-sm text-slate-500">版本信息暂不可用。</div> : null}
          </div>
        </section>

        <section className="panel border-amber-500/20 bg-amber-500/5">
          <div className="flex items-center justify-between gap-2"><div><h2 className="text-lg font-semibold text-amber-100">QQQ 0DTE 草稿校验</h2><p className="mt-1 text-xs text-amber-50/65">编辑仅生成草稿校验和差异预览，不会写入 worker，也不会下单。</p></div><span className="rounded-full border border-amber-300/30 px-2 py-1 text-[10px] text-amber-100">需要审批后发布</span></div>
          <textarea className="input-base mt-4 min-h-36 w-full font-mono text-[10px] leading-4" value={draftText} onChange={(event) => setDraftText(event.target.value)} spellCheck={false} />
          <div className="mt-3 flex flex-wrap gap-2"><button type="button" className="btn-secondary px-3 py-1.5 text-xs" disabled={draftBusy} onClick={() => void validateDraft(false)}>校验草稿</button><button type="button" className="btn-primary px-3 py-1.5 text-xs" disabled={draftBusy} onClick={() => void validateDraft(true)}>生成发布预览</button></div>
          {draftResult ? <pre className="mt-3 max-h-44 overflow-auto rounded-md border border-slate-700 bg-slate-950/60 p-2 text-[10px] leading-4 text-slate-300">{JSON.stringify(draftResult, null, 2)}</pre> : null}
        </section>
      </div>

      <div className="panel border-amber-500/20 bg-amber-500/5">
        <div className="text-sm font-medium text-amber-100">当前版本边界</div>
        <p className="mt-2 text-xs leading-5 text-amber-50/75">当前草稿功能只做校验和发布前差异预览，真实发布仍由现有 Strategy Lab 审批链路负责，避免绕过审批直接修改实盘 worker。</p>
      </div>
    </PageShell>
  );
}
