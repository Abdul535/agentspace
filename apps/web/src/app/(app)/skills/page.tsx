import type { Metadata } from "next";

import { SkillList } from "@/components/skills/skill-list";

export const metadata: Metadata = { title: "Skills · agentspace" };

// The skills every session's agent can load, from the shared skills folder (ADR-016).
export default function SkillsPage() {
  return <SkillList />;
}
