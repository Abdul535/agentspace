import type { Metadata } from "next";
import { Suspense } from "react";

import { McpServers } from "@/components/mcp/mcp-servers";

export const metadata: Metadata = { title: "MCP servers · agentspace" };

// The MCP settings page (ADR-017); the list and forms are client components backed by TanStack Query.
export default function McpPage() {
  return (
    <div className="h-full overflow-y-auto">
      {/* The list reads the sign-in result from the URL (`useSearchParams`), which needs a Suspense boundary. */}
      <Suspense fallback={<div className="mx-auto h-24 w-full max-w-2xl p-6" />}>
        <McpServers />
      </Suspense>
    </div>
  );
}
