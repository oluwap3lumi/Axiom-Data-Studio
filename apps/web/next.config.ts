import type { NextConfig } from "next";

const isDev = process.env.NODE_ENV !== "production";

// Strict CSP in production; development needs eval for React Refresh.
const csp = [
  "default-src 'self'",
  `script-src 'self' 'unsafe-inline'${isDev ? " 'unsafe-eval'" : ""}`,
  "style-src 'self' 'unsafe-inline'",
  "img-src 'self' data: blob:",
  "font-src 'self'",
  "connect-src 'self'",
  "frame-ancestors 'none'",
  "base-uri 'self'",
  "form-action 'self'",
].join("; ");

const config: NextConfig = {
  poweredByHeader: false,
  reactStrictMode: true,
  typedRoutes: false,
  // Do not let `next dev` write AGENTS.md files; project instructions live in the repo root.
  agentRules: false,
  devIndicators: { position: "bottom-right" },
  // Set by scripts/release.py to the commit being packaged: a self-contained server without the
  // optional native image library (the UI has no images to optimise).
  ...(process.env.AXIOM_RELEASE
    ? {
        output: "standalone" as const,
        generateBuildId: () => process.env.AXIOM_RELEASE ?? null,
        outputFileTracingExcludes: { "/*": ["**/node_modules/sharp/**", "**/node_modules/@img/**"] },
      }
    : {}),
  images: { unoptimized: true },
  async headers() {
    return [
      {
        source: "/:path*",
        headers: [
          { key: "Content-Security-Policy", value: csp },
          { key: "X-Content-Type-Options", value: "nosniff" },
          { key: "X-Frame-Options", value: "DENY" },
          { key: "Referrer-Policy", value: "no-referrer" },
          { key: "Permissions-Policy", value: "camera=(), microphone=(), geolocation=()" },
        ],
      },
    ];
  },
};

export default config;
