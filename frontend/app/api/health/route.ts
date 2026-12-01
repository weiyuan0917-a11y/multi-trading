import { NextResponse } from "next/server";

export const dynamic = "force-dynamic";

export function GET() {
  return NextResponse.json({
    ok: true,
    service: "multitrading-cloud-console",
    timestamp: new Date().toISOString(),
  });
}
