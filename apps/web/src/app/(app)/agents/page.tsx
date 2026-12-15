import type { Metadata } from "next";

import { Agents } from "@/components/agents/agents";

export const metadata: Metadata = { title: "Agents · agentspace" };

// The user's custom agents (ADR-059); the list, form and new-agent dialog are client components.
export default function AgentsPage() {
  return (
    <div className="h-full overflow-y-auto">
      <Agents />
    </div>
  );
}
