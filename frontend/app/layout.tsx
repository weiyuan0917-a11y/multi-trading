import "./globals.css";
import type { Metadata } from "next";
import { PublicAppShell } from "@/components/public-app-shell";

export const metadata: Metadata = {
  title: "MultiTrading",
  description: "Open source trading research and operations workspace",
  applicationName: "MultiTrading",
  icons: {
    icon: [{ url: "/brand/multitrading-mark.svg", type: "image/svg+xml" }],
    shortcut: "/brand/multitrading-mark.svg",
    apple: "/brand/multitrading-mark.svg",
  },
};

export default function RootLayout({ children }: { children: React.ReactNode }) {
  return (
    <html lang="zh-CN">
      <body className="min-h-screen">
        <div className="app-canvas relative min-h-screen">
          <PublicAppShell>{children}</PublicAppShell>
        </div>
      </body>
    </html>
  );
}
