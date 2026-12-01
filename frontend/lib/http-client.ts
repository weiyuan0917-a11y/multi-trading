export type RequestOptions = {
  timeoutMs?: number;
  retries?: number;
  cacheTtlMs?: number;
  headers?: HeadersInit;
};

type JsonApiClientConfig = {
  baseUrl: string;
  fallbackBaseUrls?: string[];
};

const DEFAULT_TIMEOUT_MS = 30000;
const DEFAULT_RETRIES = 3;
const DEFAULT_GET_CACHE_TTL_MS = 15000;
const MAX_GET_CACHE_ENTRIES = 200;
const MAX_GET_CACHE_BYTES = 64 * 1024 * 1024;
type MemoryGetCacheEntry = { expiresAt: number; data: unknown; bytes: number };
const memoryGetCache = new Map<string, MemoryGetCacheEntry>();
const inflightGetRequests = new Map<string, Promise<unknown>>();
const rateLimitCooldowns = new Map<string, { until: number; error: JsonApiError }>();

function estimateCacheBytes(value: unknown): number {
  try {
    return Math.max(1, JSON.stringify(value).length * 2);
  } catch {
    return 1024;
  }
}

function pruneMemoryGetCache(now = Date.now()): void {
  let totalBytes = 0;
  for (const [key, entry] of memoryGetCache) {
    if (entry.expiresAt <= now) {
      memoryGetCache.delete(key);
      continue;
    }
    totalBytes += entry.bytes;
  }
  while (memoryGetCache.size > MAX_GET_CACHE_ENTRIES || totalBytes > MAX_GET_CACHE_BYTES) {
    const oldest = memoryGetCache.entries().next().value as [string, MemoryGetCacheEntry] | undefined;
    if (!oldest) break;
    memoryGetCache.delete(oldest[0]);
    totalBytes -= oldest[1].bytes;
  }
}

export class JsonApiError extends Error {
  status: number;
  url: string;
  retryAfterSeconds: number;

  constructor(message: string, status: number, url: string, retryAfterSeconds = 0) {
    super(message);
    this.name = "JsonApiError";
    this.status = status;
    this.url = url;
    this.retryAfterSeconds = retryAfterSeconds;
  }
}

export function getJsonApiErrorStatus(error: unknown): number {
  return error instanceof JsonApiError ? error.status : 0;
}

const sleep = (ms: number) => new Promise((resolve) => setTimeout(resolve, ms));

function normalizeBaseUrl(value: string): string {
  return String(value || "").replace(/\/+$/, "");
}

function unique(values: string[]): string[] {
  const seen = new Set<string>();
  const out: string[] = [];
  for (const value of values) {
    const normalized = normalizeBaseUrl(value);
    if (!normalized || seen.has(normalized)) continue;
    seen.add(normalized);
    out.push(normalized);
  }
  return out;
}

function normalizeErrorMessage(rawText: string): string {
  const text = String(rawText || "").trim();
  if (!text) return "请求失败，请稍后重试";
  try {
    const parsed = JSON.parse(text) as {
      error?: unknown;
      message?: unknown;
      detail?: unknown;
      details?: unknown;
    };
    if (typeof parsed.message === "string" && parsed.message.trim()) return parsed.message.trim();
    if (typeof parsed.detail === "string" && parsed.detail.trim()) return parsed.detail.trim();
    if (parsed.detail && typeof parsed.detail === "object") {
      const detail = parsed.detail as { error?: unknown; message?: unknown; detail?: unknown };
      if (typeof detail.message === "string" && detail.message.trim()) return detail.message.trim();
      if (typeof detail.detail === "string" && detail.detail.trim()) return detail.detail.trim();
      if (typeof detail.error === "string" && detail.error.trim()) return detail.error.trim();
    }
    if (typeof parsed.error === "string" && parsed.error.trim()) return parsed.error.trim();
  } catch {}
  return text;
}

function buildUrl(base: string, path: string): string {
  const rawPath = String(path || "");
  if (/^https?:\/\//i.test(rawPath)) return rawPath;
  return `${normalizeBaseUrl(base)}${rawPath.startsWith("/") ? rawPath : `/${rawPath}`}`;
}

function isFetchNetworkError(error: unknown): boolean {
  if (!(error instanceof Error)) return false;
  const message = String(error.message || "").toLowerCase();
  return error.name === "TypeError" && (message.includes("failed to fetch") || message.includes("fetch failed"));
}

/**
 * Browsers and Node/undici do not use one stable AbortError shape. In
 * particular, an aborted fetch can surface as a plain Error whose message is
 * "signal is aborted without reason". Normalize all known variants before
 * they reach page-level error state.
 */
export function isRequestAbortError(error: unknown): boolean {
  if (!(error instanceof Error)) return false;
  const name = String(error.name || "").toLowerCase();
  const message = String(error.message || "").toLowerCase();
  return (
    name === "aborterror" ||
    name === "timeouterror" ||
    message.includes("aborterror") ||
    message.includes("signal is aborted") ||
    message.includes("aborted without reason") ||
    message.includes("operation was aborted")
  );
}

function networkErrorMessage(path: string, bases: string[]): string {
  const endpoint = String(path || "");
  const candidates = bases.length ? bases : ["http://127.0.0.1:8010"];
  return [
    "无法连接本地后端 API。请确认 MultiTradingLauncher.exe 已启动，或在浏览器打开 http://127.0.0.1:8010/health 检查后端是否在线。",
    `请求接口：${endpoint}`,
    `已尝试地址：${candidates.join(", ")}`,
  ].join("\n");
}

function cacheKeyFor(url: string, method: string): string {
  return `${method}:${url}`;
}

export function createJsonApiClient(config: JsonApiClientConfig) {
  const bases = unique([config.baseUrl, ...(config.fallbackBaseUrls || [])]);

  async function requestJson<T>(path: string, init?: RequestInit, options?: RequestOptions): Promise<T> {
    const timeoutMs = options?.timeoutMs ?? DEFAULT_TIMEOUT_MS;
    const retries = options?.retries ?? DEFAULT_RETRIES;
    const cacheTtlMs = Math.max(0, options?.cacheTtlMs ?? DEFAULT_GET_CACHE_TTL_MS);
    const method = String(init?.method || "GET").toUpperCase();
    const candidateBases = /^https?:\/\//i.test(String(path || "")) ? [""] : bases;
    let lastErr: unknown;

    for (const base of candidateBases) {
      const url = buildUrl(base, path);
      const baseHeaders = {
        ...((init?.headers || {}) as Record<string, string>),
        ...((options?.headers || {}) as Record<string, string>),
      };
      const cacheKey = cacheKeyFor(url, method);
      const cooldown = rateLimitCooldowns.get(cacheKey);
      if (cooldown && cooldown.until > Date.now()) throw cooldown.error;
      rateLimitCooldowns.delete(cacheKey);
      if (method === "GET" && cacheTtlMs > 0) {
        pruneMemoryGetCache();
        const cached = memoryGetCache.get(cacheKey);
        if (cached && cached.expiresAt > Date.now()) {
          memoryGetCache.delete(cacheKey);
          memoryGetCache.set(cacheKey, cached);
          return cached.data as T;
        }
      }
      if (method === "GET") {
        const pending = inflightGetRequests.get(cacheKey);
        if (pending) return pending as Promise<T>;
      }

      const execute = async () => {
        for (let attempt = 0; attempt <= retries; attempt += 1) {
          const controller = new AbortController();
          const timer = setTimeout(() => controller.abort(), timeoutMs);
          try {
            const res = await fetch(url, {
              ...init,
              headers: baseHeaders,
              cache: "no-store",
              signal: controller.signal,
            });
            clearTimeout(timer);
            if (!res.ok) {
              const body = await res.text();
              const retryHeader = res.headers.get("Retry-After");
              const retrySeconds = retryHeader && Number.isFinite(Number(retryHeader))
                ? Number(retryHeader)
                : Math.max(0, (Date.parse(retryHeader || "") - Date.now()) / 1000);
              const error = new JsonApiError(normalizeErrorMessage(body), res.status, url,
                res.status === 429 ? Math.max(1, retrySeconds || 3) : 0);
              if (res.status === 429) {
                for (const [key, value] of rateLimitCooldowns) {
                  if (value.until <= Date.now()) rateLimitCooldowns.delete(key);
                }
                rateLimitCooldowns.set(cacheKey, { until: Date.now() + error.retryAfterSeconds * 1000, error });
              }
              throw error;
            }
            const raw = await res.text();
            const data = (raw ? JSON.parse(raw) : {}) as T;
            if (method === "GET" && cacheTtlMs > 0) {
              memoryGetCache.delete(cacheKey);
              memoryGetCache.set(cacheKey, {
                expiresAt: Date.now() + cacheTtlMs,
                data,
                bytes: estimateCacheBytes(data),
              });
              pruneMemoryGetCache();
            }
            return data;
          } catch (err) {
            clearTimeout(timer);
            lastErr = err;
            if (err instanceof JsonApiError && err.status === 429) throw err;
            if (attempt < retries) {
              const backoffMs = 500 * 2 ** attempt;
              const jitterMs = Math.floor(Math.random() * 300);
              await sleep(backoffMs + jitterMs);
            }
          }
        }
        throw lastErr instanceof Error ? lastErr : new Error(String(lastErr));
      };
      const requestPromise = execute().finally(() => {
        if (method === "GET" && inflightGetRequests.get(cacheKey) === requestPromise) {
          inflightGetRequests.delete(cacheKey);
        }
      });
      if (method === "GET") {
        inflightGetRequests.set(cacheKey, requestPromise);
      }
      try {
        return await requestPromise;
      } catch (err) {
        lastErr = err;
        // A second local backend uses the same broker quota; changing the base
        // URL must not bypass the account's cooldown.
        if (err instanceof JsonApiError && err.status === 429) throw err;
      }
    }

    if (isRequestAbortError(lastErr)) {
      throw new Error("\u8bf7\u6c42\u8d85\u65f6\uff0c\u8bf7\u7a0d\u540e\u91cd\u8bd5");
    }
    if (isFetchNetworkError(lastErr)) {
      throw new Error(networkErrorMessage(path, bases));
    }
    throw lastErr instanceof Error ? lastErr : new Error(String(lastErr));
  }

  return {
    get<T>(path: string, options?: RequestOptions): Promise<T> {
      return requestJson<T>(path, undefined, options);
    },
    post<T>(path: string, body: unknown, options?: RequestOptions): Promise<T> {
      return requestJson<T>(
        path,
        {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(body),
        },
        options
      );
    },
    put<T>(path: string, body: unknown, options?: RequestOptions): Promise<T> {
      return requestJson<T>(
        path,
        {
          method: "PUT",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(body),
        },
        options
      );
    },
    patch<T>(path: string, body: unknown, options?: RequestOptions): Promise<T> {
      return requestJson<T>(
        path,
        {
          method: "PATCH",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(body),
        },
        options
      );
    },
    delete<T>(path: string, options?: RequestOptions): Promise<T> {
      return requestJson<T>(path, { method: "DELETE" }, options);
    },
  };
}
