import { createJsonApiClient } from "@/lib/http-client";

export type LocalAgentStatus = {
  ok?: boolean;
  agent?: string;
  version?: string;
  apiVersion?: string;
};

export const LOCAL_AGENT_API_VERSION = "v1";
export const LOCAL_AGENT_API_BASE =
  process.env.NEXT_PUBLIC_LOCAL_AGENT_API_BASE ||
  "/local-agent";
const LOCAL_AGENT_API_FALLBACK_BASES = [
  "http://127.0.0.1:8010",
  "http://localhost:8010",
].filter((base) => process.env.NEXT_PUBLIC_LOCAL_AGENT_API_FALLBACK_ENABLED !== "false" && base !== LOCAL_AGENT_API_BASE);

export function localAgentWebSocketUrl(path: string): string {
  // Next's route handler proxies HTTP only. Use the local backend directly for
  // WebSocket upgrades while keeping REST calls same-origin through /local-agent.
  const base =
    process.env.NEXT_PUBLIC_LOCAL_AGENT_WS_BASE ||
    process.env.NEXT_PUBLIC_API_BASE ||
    "http://127.0.0.1:8010";
  const normalized = String(base).replace(/\/+$/, "").replace(/^http/i, "ws");
  return `${normalized}${String(path || "").startsWith("/") ? path : `/${path}`}`;
}

export const localAgentApi = createJsonApiClient({
  baseUrl: LOCAL_AGENT_API_BASE,
  fallbackBaseUrls: LOCAL_AGENT_API_FALLBACK_BASES,
});

export const localAgentGet = localAgentApi.get;
export const localAgentPost = localAgentApi.post;
export const localAgentPut = localAgentApi.put;
export const localAgentPatch = localAgentApi.patch;
export const localAgentDelete = localAgentApi.delete;

export async function localAgentHealth(): Promise<LocalAgentStatus> {
  return localAgentGet<LocalAgentStatus>("/health", { cacheTtlMs: 0, retries: 0, timeoutMs: 5000 });
}
