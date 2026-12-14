import type { Metadata } from "next";

import { PromptTemplates } from "@/components/templates/prompt-templates";

export const metadata: Metadata = { title: "Prompt templates · agentspace" };

// The user's saved prompts, typed as `/name args` in the composer (ADR-044); the list and forms are client components.
export default function TemplatesPage() {
  return (
    <div className="h-full overflow-y-auto">
      <PromptTemplates />
    </div>
  );
}
