"use client";

import { Hourglass } from "lucide-react";

import type { ServerBusyError } from "@/lib/api/transfers";
import { useSecondsLeft } from "@/lib/use-seconds-left";
import { cn } from "@/lib/utils";

/** A transfer waiting out a busy server (ADR-086): why it is taking longer, and when it asks again on its own. */
export function BusyCue({ busy, className }: { busy: ServerBusyError; className?: string }) {
  // Keyed by the deadline: each refusal counts down on its own clock, never from where the last one stopped.
  return <Countdown key={busy.retryAt} until={busy.retryAt} className={className} />;
}

// The cue's line: seconds until the next try, then that it is trying.
function Countdown({ until, className }: { until: number; className?: string }) {
  const left = useSecondsLeft(until);
  return (
    <p role="status" className={cn("flex items-center gap-1.5 text-xs text-pretty text-muted-foreground", className)}>
      <Hourglass className="size-3.5 shrink-0 text-link" strokeWidth={1.75} aria-hidden />
      {/* The count is for the eyes: read aloud, it would be spoken again every second. */}
      <span aria-hidden className="tabular-nums">
        {left > 0 ? `The server is busy sending other files: trying again in ${left} s` : "Trying again…"}
      </span>
      <span className="sr-only">The server is busy sending other files. Trying again shortly.</span>
    </p>
  );
}
