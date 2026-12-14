import type { Metadata } from "next";

import { Schedules } from "@/components/schedules/schedules";

export const metadata: Metadata = { title: "Schedules · agentspace" };

// The scheduled runs page (ADR-046); the list and form are client components backed by TanStack Query.
export default function SchedulesPage() {
  return (
    <div className="h-full overflow-y-auto">
      <Schedules />
    </div>
  );
}
