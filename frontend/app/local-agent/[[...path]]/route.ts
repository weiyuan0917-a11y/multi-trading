import { NextRequest } from "next/server";

const LOCAL_AGENT_TARGET =
  process.env.LOCAL_AGENT_API_BASE ||
  process.env.NEXT_PUBLIC_LOCAL_AGENT_TARGET_BASE ||
  "http://127.0.0.1:8010";

const HOP_BY_HOP_HEADERS = new Set([
  "connection",
  "content-length",
  "host",
  "keep-alive",
  "proxy-authenticate",
  "proxy-authorization",
  "te",
  "trailer",
  "transfer-encoding",
  "upgrade",
]);

function targetUrl(req: NextRequest, pathParts?: string[]): string {
  const url = new URL(req.url);
  const target = new URL((pathParts || []).join("/"), LOCAL_AGENT_TARGET.replace(/\/+$/, "") + "/");
  target.search = url.search;
  return target.toString();
}

function isTemporaryUpstreamError(error: unknown): boolean {
  if (!(error instanceof Error)) return false;
  const name = String(error.name || "").toLowerCase();
  const message = String(error.message || "").toLowerCase();
  const cause = error.cause instanceof Error ? String(error.cause.message || "").toLowerCase() : "";
  return (
    name === "aborterror" ||
    name === "timeouterror" ||
    message.includes("signal is aborted") ||
    message.includes("aborted without reason") ||
    message.includes("operation was aborted") ||
    message.includes("failed to fetch") ||
    message.includes("fetch failed") ||
    cause.includes("econnrefused") ||
    cause.includes("connection refused") ||
    cause.includes("socket closed")
  );
}

async function proxy(req: NextRequest, ctx: { params: Promise<{ path?: string[] }> }) {
  try {
    const { path } = await ctx.params;
    const headers = new Headers(req.headers);
    for (const header of HOP_BY_HOP_HEADERS) headers.delete(header);
    const body = req.method === "GET" || req.method === "HEAD" ? undefined : await req.arrayBuffer();
    const res = await fetch(targetUrl(req, path), {
      method: req.method,
      headers,
      body,
      cache: "no-store",
      redirect: "manual",
    });
    const outHeaders = new Headers(res.headers);
    for (const header of HOP_BY_HOP_HEADERS) outHeaders.delete(header);
    return new Response(res.body, { status: res.status, statusText: res.statusText, headers: outHeaders });
  } catch (error) {
    if (!isTemporaryUpstreamError(error)) throw error;
    return Response.json(
      {
        error: "local_agent_temporarily_unavailable",
        message: "本地后端正在重启或暂时不可用，请稍后重试。",
      },
      {
        status: 503,
        headers: { "Retry-After": "2", "Cache-Control": "no-store" },
      }
    );
  }
}

export const GET = proxy;
export const POST = proxy;
export const PUT = proxy;
export const PATCH = proxy;
export const DELETE = proxy;
