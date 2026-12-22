"use client";

import { Hourglass } from "lucide-react";

import { RATE_LIMITED } from "@/lib/api/rate-limit";
import { useSecondsLeft } from "@/lib/use-seconds-left";

/** A run the API refused over a rate limit before it started (ADR-085): the wait left, counting down, and that
 * nothing was lost. */
export function RateLimitCue({ until }: { until: number }) {
  const left = useSecondsLeft(until);
  return (
    <div role="status" className="mb-3 flex flex-col gap-0.5 border px-3 py-2 text-sm">
      <p className="flex items-center gap-2">
        <Hourglass className="size-4 shrink-0 text-link" strokeWidth={1.75} aria-hidden />
        {/* The count is for the eyes: read aloud, it would be spoken again every second. */}
        <span aria-hidden className="tabular-nums">
          {left > 0 ? `Too many requests: try again in ${left} s` : "You can try again now"}
        </span>
        <span className="sr-only">{left > 0 ? RATE_LIMITED : "You can try again now."}</span>
      </p>
      <p className="pl-6 text-xs text-pretty text-muted-foreground">
        Nothing was sent or started, so nothing is lost.
      </p>
    </div>
  );
}
