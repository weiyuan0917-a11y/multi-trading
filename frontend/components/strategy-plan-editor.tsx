"use client";

import Link from "next/link";
import { strategyWorkspaceHref } from "@/lib/option-strategy-workspace";
import { useEffect, useState } from "react";
import { localAgentGet, localAgentPost, localAgentPut } from "@/lib/local-agent-api";

type Value = string | number | boolean;
type Field = { key: string; label: string; group: string; kind: "boolean" | "time" | "number" | "percent"; min: number; max: number; step: number; unit: string };
type Template = { id: string; label: string; fields: Field[] };
type Diff = { field: string; before: unknown; after: unknown };
type Submission = { run_id: string; candidate_id: string; href: string };
type Draft = { revision: number; template_id: string; changes: Record<string, Value>; base_revision: string; diff: Diff[]; submission?: Submission };
type EditorState = { owner_id: string; instance: string; base_revision: string; account_id?: string; parameters: Record<string, unknown>; defaults: Record<string, Value>; templates: Template[]; draft: Draft | null };
type Preview = { diff: Diff[]; target_hash: string };
const requestOptions = { retries: 0, timeoutMs: 20000, cacheTtlMs: 0 };
const signature = (template: string, changes: Record<string, Value>) => JSON.stringify({ template, changes });
const show = (value: unknown) => value == null ? "未显式设置（沿用引擎默认）" : typeof value === "boolean" ? value ? "开启" : "关闭" : String(value);

export function StrategyPlanEditor({ instance, owner, onDirtyChange }: { instance: "0dte" | "1dte"; owner: string; onDirtyChange: (dirty: boolean) => void }) {
  const [open, setOpen] = useState(false);
  const [state, setState] = useState<EditorState | null>(null);
  const [templateId, setTemplateId] = useState("");
  const [scope, setScope] = useState("");
  const [changes, setChanges] = useState<Record<string, Value>>({});
  const [savedSignature, setSavedSignature] = useState("");
  const [preview, setPreview] = useState<Preview | null>(null);
  const [submission, setSubmission] = useState<Submission | null>(null);
  const [busy, setBusy] = useState("");
  const [error, setError] = useState("");
  const [message, setMessage] = useState("");
  const [stale, setStale] = useState(false);
  const [confirmReset, setConfirmReset] = useState(false);
  const dirty = !!state && signature(templateId, changes) !== savedSignature;
  const preventDirtyNavigation = (event: React.MouseEvent) => { if (dirty) event.preventDefault(); };
  const navigationTitle = dirty ? "请先保存草稿再离开配置编辑" : undefined;
  useEffect(() => { onDirtyChange(dirty); }, [dirty, onDirtyChange]);
  useEffect(() => {
    if (!dirty) return;
    const warn = (event: BeforeUnloadEvent) => { event.preventDefault(); event.returnValue = ""; };
    window.addEventListener("beforeunload", warn);
    return () => window.removeEventListener("beforeunload", warn);
  }, [dirty]);

  async function load(restoreDraft = true) {
    setBusy("load"); setError(""); setMessage("");
    try {
      const next = await localAgentGet<EditorState>(`/agent-strategy-lab/plan-config?instance=${instance}`, requestOptions);
      if (next.instance !== instance || (owner && next.owner_id !== owner)) throw new Error("返回的配置归属与当前实例不匹配，请检查实例配置后重试。");
      const draft = restoreDraft ? next.draft : null;
      const template = draft?.template_id || String(next.parameters.strategy_variant || next.defaults.strategy_variant);
      const edits = draft?.changes || {};
      setState(next); setTemplateId(template); setChanges(edits); setScope("");
      // Rebuilding an existing draft counts as an edit until explicitly saved.
      setSavedSignature(!restoreDraft && next.draft ? "rebuild" : signature(template, edits));
      setStale(!!draft && draft.base_revision !== next.base_revision);
      setPreview(null); setSubmission(draft?.submission || null); setConfirmReset(false);
      setMessage(draft ? `已载入草稿 v${draft.revision}。` : "已载入当前保存配置。");
    } catch (exc) { setError(exc instanceof Error ? exc.message : "读取配置失败。"); }
    finally { setBusy(""); }
  }
  const template = state?.templates.find(item => item.id === templateId);
  const variants = String(state?.parameters.multi_strategy_variants ?? state?.defaults.multi_strategy_variants ?? "").split(",").map(item => item.trim()).filter(Boolean);
  const fields = (scope ? state?.templates.find(item => item.id === scope) : template)?.fields || [];
  const groups = Array.from(new Set(fields.map(field => field.group)));
  const prefix = scope ? `multi_strategy_strategy_configs.${scope}.` : "";
  function storedValue(field: Field): Value {
    const overrides = state?.parameters.multi_strategy_strategy_configs as Record<string, Record<string, Value>> | undefined;
    const changeKey = prefix + field.key;
    if (scope && overrides?.[scope]?.[field.key] == null && changes[changeKey] !== undefined) return changes[changeKey];
    const value = (scope ? overrides?.[scope]?.[field.key] : undefined) ?? state?.parameters[field.key] ?? state?.defaults[field.key];
    return field.kind === "percent" ? Number((Number(value) * 100).toFixed(8)) : value as Value;
  }
  function update(field: Field, value: Value) {
    const key = prefix + field.key;
    setChanges(previous => {
      const next = { ...previous };
      if (value === storedValue(field)) delete next[key]; else next[key] = value;
      return next;
    });
    setPreview(null); setSubmission(null); setError(""); setMessage("");
  }
  const body = { base_revision: state?.base_revision, template_id: templateId, changes, revision: state?.draft?.revision || 0 };
  async function act(action: "preview" | "draft" | "submit") {
    if (!state) return;
    setBusy(action); setError(""); setMessage("");
    try {
      if (Object.values(changes).some(value => value === "")) throw new Error("请填写完整的参数值，再查看差异。");
      const endpoint = `/agent-strategy-lab/plan-config/${action}?instance=${instance}`;
      if (action === "preview") {
        const result = await localAgentPost<Preview>(endpoint, body, requestOptions);
        setPreview(result); setMessage(result.diff.length ? `共 ${result.diff.length} 项参数变化，请核对下方差异。` : "参数没有变化。");
      } else if (action === "draft") {
        const result = await localAgentPut<{ draft: Draft }>(endpoint, body, requestOptions);
        setState({ ...state, draft: result.draft }); setSavedSignature(signature(templateId, changes));
        setSubmission(null); setMessage(`草稿 v${result.draft.revision} 已保存。下一步提交候选验证。`);
      } else {
        const result = await localAgentPost<Submission>(endpoint, { revision: state.draft?.revision }, requestOptions);
        setSubmission(result); setMessage("候选已创建。请进入实验室运行验证，通过后再人工批准。");
      }
    } catch (exc) { setError(exc instanceof Error ? exc.message : "操作失败，请重试。"); }
    finally { setBusy(""); }
  }

  return <section className="panel space-y-4" aria-labelledby="plan-editor-title">
    <div className="flex flex-wrap items-start justify-between gap-3">
      <div><h2 id="plan-editor-title" className="section-title">统一配置</h2><p className="mt-1 text-sm text-slate-400">编辑草稿 → 核对差异 → 提交验证 → 人工批准</p></div>
      <Link href={`/strategy/qqq-${instance}`} aria-disabled={dirty} onClick={preventDirtyNavigation} title={navigationTitle} className="btn-secondary text-sm">完整策略配置 →</Link>
      <button className="btn-secondary text-sm" disabled={!!busy || (open && dirty)} onClick={() => { setOpen(!open); if (!open && !state) void load(); }}>{open ? "收起配置" : "编辑配置草稿"}</button>
    </div>
    {open && <>
      {busy === "load" && <p role="status" className="text-sm text-slate-400">正在读取配置…</p>}
      {error && <p role="alert" className="rounded-lg border border-amber-400/40 p-3 text-sm text-amber-200">{error}</p>}
      {message && <p role="status" className="text-sm text-cyan-200">{message}</p>}
      {stale && <p role="alert" className="text-sm text-amber-200">原配置已变化，现有草稿需要按最新配置重建。可先查看原草稿参数，再点击下方重建按钮。</p>}
      {state && <>
        <div className="flex flex-wrap gap-4 text-xs text-slate-400"><span>实例：QQQ {instance.toUpperCase()}</span><span>账户：{state.account_id || "沿用原配置"}</span><span>{state.draft ? `已保存 v${state.draft.revision}` : "尚无草稿"}{dirty ? " · 有未保存修改" : ""}</span></div>
        <fieldset disabled={!!busy || stale} className="space-y-5 disabled:opacity-60">
          <label className="block text-sm text-slate-300">策略模板<select aria-label="策略模板" value={templateId} disabled={Object.keys(changes).length > 0} className="input-base mt-2" onChange={event => { setTemplateId(event.target.value); setScope(""); setPreview(null); setSubmission(null); setMessage(""); }}>
            {state.templates.map(item => <option value={item.id} key={item.id}>{item.label}</option>)}
          </select></label>
          <div className="rounded-lg border border-cyan-500/20 bg-cyan-500/5 p-3 text-xs leading-5 text-slate-300">
            <p className="font-medium text-cyan-200">参数层级</p>
            <p className="mt-1">这里维护可审核的统一参数草稿：共享限制、期权流和当前策略模板的常用参数。</p>
            {templateId === "multi_strategy" ? <p className="mt-1">多策略优选请先选择编辑范围；选择具体策略后，表单会显示该策略的独有参数，并保存到对应策略覆盖项。</p> : <p className="mt-1">当前模板的策略独有参数会显示在下方；需要完整字段、执行设置或高级 JSON 时，请进入完整策略配置。</p>}
            <Link href={`/strategy/qqq-${instance}`} aria-disabled={dirty} onClick={preventDirtyNavigation} title={navigationTitle} className="mt-2 inline-block text-cyan-300 underline">打开完整策略配置（全部独有参数） →</Link>
          </div>
          {Object.keys(changes).length > 0 && <p className="text-xs text-slate-500">切换模板前，请先重建表单以清除当前字段修改。</p>}
          {templateId === "multi_strategy" && <label className="block text-sm text-slate-300">编辑范围<select aria-label="编辑范围" className="input-base mt-2" value={scope} onChange={event => setScope(event.target.value)}>
            <option value="">共享限制与期权流</option>{variants.map(variant => <option key={variant} value={variant}>{state.templates.find(item => item.id === variant)?.label || variant} · 独立参数</option>)}
          </select><span className="mt-2 block text-xs text-slate-500">沿用现有策略组合及顺序；独立参数优先于共享参数。</span></label>}
          {groups.map(group => <div key={group} className="space-y-3 border-t border-slate-800 pt-4"><h3 className="text-sm font-medium text-slate-200">{group}</h3><div className="grid gap-4 md:grid-cols-2 xl:grid-cols-3">
            {fields.filter(field => field.group === group).map(field => {
              const key = prefix + field.key;
              const value = changes[key] ?? storedValue(field);
              const changed = Object.prototype.hasOwnProperty.call(changes, key);
              return <label key={key} className={`min-w-0 rounded-lg border p-3 text-xs ${changed ? "border-cyan-500/50" : "border-slate-800"}`}>
                <span className="block text-slate-300">{field.label}{field.unit ? `（${field.unit}）` : ""}{changed ? " · 已修改" : ""}</span>
                {field.kind === "boolean" ? <select aria-label={field.label} className="input-base mt-2" value={value === true ? "true" : "false"} onChange={event => update(field, event.target.value === "true")}><option value="false">关闭</option><option value="true">开启</option></select> : <input aria-label={field.label} className="input-base mt-2" type={field.kind === "time" ? "time" : "number"} min={field.kind === "time" ? undefined : field.min} max={field.kind === "time" ? undefined : field.max} step={field.kind === "time" ? 60 : field.step} value={String(value ?? "")} onChange={event => update(field, field.kind === "time" || event.target.value === "" ? event.target.value : Number(event.target.value))} />}
                <span className="mt-2 block break-all font-mono text-[10px] text-slate-500">{field.key}</span>
              </label>;
            })}
          </div></div>)}
        </fieldset>
        {preview && <div className="space-y-3" aria-label="参数差异预览"><h3 className="text-sm font-medium">参数差异 · {preview.diff.length} 项</h3><p className="text-xs text-slate-500">以下为引擎保存值；比例字段按小数保存，例如 35% 对应 0.35。</p><div className="max-h-80 overflow-auto"><table className="w-full text-left text-xs"><thead><tr className="text-slate-500"><th className="p-2">字段</th><th className="p-2">原值</th><th className="p-2">新值</th></tr></thead><tbody>{preview.diff.map(row => <tr key={row.field} className="border-t border-slate-800"><td className="break-all p-2 font-mono">{row.field}</td><td className="p-2">{show(row.before)}</td><td className="p-2 text-cyan-200">{show(row.after)}</td></tr>)}</tbody></table></div></div>}
        <div className="flex flex-wrap gap-2">
          <button className="btn-secondary text-sm" disabled={!!busy || stale} onClick={() => void act("preview")}>{busy === "preview" ? "正在核对…" : "1. 查看参数差异"}</button>
          <button className="btn-secondary text-sm" disabled={!!busy || stale || !dirty || !preview} onClick={() => void act("draft")}>{busy === "draft" ? "正在保存…" : "2. 保存草稿"}</button>
          <button className="btn-primary text-sm" disabled={!!busy || stale || dirty || !state.draft?.diff.length || !!submission} onClick={() => void act("submit")}>{busy === "submit" ? "正在提交…" : "3. 提交研究候选"}</button>
        </div>
        {submission && <Link href={strategyWorkspaceHref("experiments", { instance, runId: submission.run_id, candidateId: submission.candidate_id })} className="block text-sm text-cyan-300">前往实验与验证核对候选 →</Link>}
        <p className="text-xs leading-5 text-slate-500">保存和提交只记录草稿与候选。人工批准后记录发布版本，再到“发布与运行”核对受控加载与 Worker 确认。百分比在表单中按百分数填写；账户、采集器、执行设置和未在此列出的策略独有参数，请在<Link href={`/strategy/qqq-${instance}`} aria-disabled={dirty} onClick={preventDirtyNavigation} title={navigationTitle} className="text-cyan-300 underline">完整策略配置</Link>中管理。</p>
      </>}
      <div className="flex flex-wrap items-center gap-3 text-xs">
        <button className="text-slate-400 underline" disabled={!!busy || dirty} onClick={() => void load()}>重新读取草稿</button>
        {state && <button className="text-slate-400 underline" disabled={!!busy} onClick={() => setConfirmReset(true)}>按最新配置重建表单</button>}
        {confirmReset && <div className="flex flex-wrap items-center gap-3 text-amber-200"><span>将清除表单修改；保存后会替换旧草稿。</span><button className="underline" disabled={!!busy} onClick={() => void load(false)}>确认重建</button><button className="underline" onClick={() => setConfirmReset(false)}>取消</button></div>}
      </div>
    </>}
  </section>;
}
