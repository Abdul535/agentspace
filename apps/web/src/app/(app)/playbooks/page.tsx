import type { Metadata } from "next";

import { Playbooks } from "@/components/playbooks/playbooks";

export const metadata: Metadata = { title: "Playbooks · agentspace" };

// The user's saved multi-step recipes (ADR-057); the list, form and run dialog are client components.
export default function PlaybooksPage() {
  return (
    <div className="h-full overflow-y-auto">
      <Playbooks />
    </div>
  );
}
