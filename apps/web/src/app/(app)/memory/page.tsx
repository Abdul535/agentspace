import type { Metadata } from "next";

import { MemoryPage } from "@/components/memory/memory-page";

export const metadata: Metadata = { title: "Memory · agentspace" };

// What the agent remembers about the user between chats (ADR-065); the list and forms are client components.
export default function Memory() {
  return (
    <div className="h-full overflow-y-auto">
      <MemoryPage />
    </div>
  );
}
