const path = require("path");

// Keep the development compiler cache separate from production output. This
// prevents a crashed Turbopack/PostCSS worker from poisoning the next Launcher start.
const distDir = process.env.NEXT_DIST_DIR || (process.env.NODE_ENV === "development" ? ".next-dev" : undefined);

/** @type {import('next').NextConfig} */
const nextConfig = {
  reactStrictMode: true,
  distDir,
  allowedDevOrigins: ['192.168.1.9', 'localhost', '127.0.0.1', '::1'],
  agentRules: false,
  turbopack: {
    root: path.resolve(__dirname),
  },
};

module.exports = nextConfig;
