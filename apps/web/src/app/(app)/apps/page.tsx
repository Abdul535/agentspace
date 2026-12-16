import type { Metadata } from "next";

import { AppsPage } from "@/components/apps/apps-page";

export const metadata: Metadata = { title: "Apps · agentspace" };

// The apps the agent can reach through Composio, connected and disconnected here (ADR-068).
export default function Apps() {
  return (
    <div className="h-full overflow-y-auto">
      <AppsPage />
    </div>
  );
}
