import type { NextConfig } from "next";

// The browser calls the FastAPI backend at /api/* on this origin, so no CORS is needed.
const apiUrl = process.env.API_URL ?? "http://127.0.0.1:8000";

const nextConfig: NextConfig = {
  rewrites: async () => [{ source: "/api/:path*", destination: `${apiUrl}/:path*` }],
  experimental: {
    // The proxy gives up on a silent API response after 30 s by default. Testing an MCP server can first
    // create the user's test sandbox and then download the server with `npx` (ADR-036), which takes longer.
    proxyTimeout: 600_000, // above the API's own limits, so the API, not the proxy, says what went wrong
  },
  cacheComponents: true,
  partialPrefetching: true,
  reactCompiler: true,
  turbopack: {
    rules: {
      "*.css": {
        loaders: ["@tailwindcss/turbopack"],
        as: "*.css",
      },
    },
  },
};

export default nextConfig;
