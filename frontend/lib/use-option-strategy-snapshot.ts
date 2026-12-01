"use client";

import useSWR from "swr";
import { localAgentGet } from "./local-agent-api";
import { buildSwrOptions } from "./swr-config";
import type { RuntimeMonitorStatus, StrategyPlanOverview, StrategyWorkspaceOverview, StrategyWorkspaceSnapshot } from "./strategy-plan";
import type { StrategyInstance } from "./option-strategy-workspace";

export function useOptionStrategySnapshot(instance: StrategyInstance) {
  const owner = "";
  const enabled = instance === "0dte" || instance === "1dte";
  const options = buildSwrOptions(30000, 5000, { keepPreviousData: false, shouldRetryOnError: false });
  // The workspace snapshot is the single read model for plan/version/release
  // relationships.  Runtime monitor remains a separate command/health read so
  // stale health data cannot silently become a version confirmation.
  const overview = useSWR<StrategyWorkspaceSnapshot>(enabled ? ["strategy-workspace-snapshot", owner, instance] : null,
    () => localAgentGet(`/agent-strategy-lab/workspace-snapshot?instance=${instance}`, { cacheTtlMs: 0, retries: 0, timeoutMs: 12000 }), options);
  const workspaceOverview = useSWR<StrategyWorkspaceOverview>(enabled ? ["strategy-workspace-overview", owner] : null,
    () => localAgentGet("/agent-strategy-lab/workspace-overview", { cacheTtlMs: 0, retries: 0, timeoutMs: 12000 }), options);
  const runtime = useSWR<RuntimeMonitorStatus>(enabled ? ["strategy-runtime-monitor", owner, instance] : null,
    () => localAgentGet(`/agent-strategy-lab/runtime-monitor?instance=${instance}`, { cacheTtlMs: 0, retries: 0, timeoutMs: 12000 }), options);
  const snapshot = overview.data?.instance === instance && (!owner || overview.data.owner_id === owner) ? overview.data : undefined;
  const legacyPlan = snapshot?.legacy_projection?.plan_overview;
  const canonicalRelease = snapshot?.canonical?.current_release;
  const plan = legacyPlan ? {
    ...legacyPlan,
    configuration: {
      ...legacyPlan.configuration,
      release: canonicalRelease ? {
        ...legacyPlan.configuration.release,
        release_id: canonicalRelease.legacy_release_id || canonicalRelease.release_id,
        approval_id: canonicalRelease.approval_id || legacyPlan.configuration.release.approval_id,
        candidate_id: canonicalRelease.candidate_id || legacyPlan.configuration.release.candidate_id,
        config_hash: canonicalRelease.config_hash || canonicalRelease.version_config_hash || legacyPlan.configuration.release.config_hash,
        strategy_version_id: canonicalRelease.version_id || undefined,
      } : legacyPlan.configuration.release,
    },
  } satisfies StrategyPlanOverview : undefined;
  const monitor = runtime.data?.instance === instance && (!owner || runtime.data.owner_id === owner) ? runtime.data : undefined;
  return { owner, snapshot, plan, monitor, overview, workspaceOverview, runtime,
    unavailable: !!overview.error, runtimeUnavailable: !!runtime.error };
}
