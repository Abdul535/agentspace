"use client";

import { Hourglass, X } from "lucide-react";
import { useEffect, useState } from "react";

import { Button } from "@/components/ui/button";
import { Tooltip, TooltipContent, TooltipTrigger } from "@/components/ui/tooltip";
import { RATE_LIMITED, clearRateLimits, useRateLimits } from "@/lib/api/rate-limit";
import { useSecondsLeft } from "@/lib/use-seconds-left";
import { cn } from "@/lib/utils";

// How long "You can try again now" stays up once the wait is over, before the notice leaves.
const DONE_SHOWN_MS = 4000;
// The exit fade's length (`duration-exit`), after which the notice is gone.
const EXIT_MS = 100;

/**
 * Says how long to wait after the API refused a request over a rate limit (ADR-085), counting down, wherever the
 * refusal landed: a panel's poll, a list, a button. A run the chat starts says so in the chat instead.
 */
export function RateLimitNotice() {
  const refusals = useRateLimits();
  if (refusals.length === 0) return null;
  // The wait that ends last: until then, something the user does may still be refused.
  const until = Math.max(...refusals.map((refusal) => refusal.retryAt));
  return <Notice until={until} />;
}

// The notice for a wait that ends at `until`; a newer refusal moves `until` and brings it back if it was leaving.
function Notice({ until }: { until: number }) {
  const left = useSecondsLeft(until);
  // The wait the notice is leaving for; a later `until` isn't it, so the notice stays.
  const [leavingFor, setLeavingFor] = useState<number | null>(null);
  const leaving = leavingFor === until;

  // An effect, not a query: it only times the notice's own exit, once the wait is over and said so.
  useEffect(() => {
    if (left > 0) return;
    const timer = setTimeout(() => setLeavingFor(until), DONE_SHOWN_MS);
    return () => clearTimeout(timer);
  }, [left, until]);
  useEffect(() => {
    if (!leaving) return;
    const timer = setTimeout(clearRateLimits, EXIT_MS);
    return () => clearTimeout(timer);
  }, [leaving]);

  return (
    <div
      className={cn(
        // Over the sidebar's foot and no wider than it, the one place no page keeps its controls: on the right it
        // would cover the composer's Send button on a laptop-sized window, or a card's buttons.
        "fixed bottom-3 left-3 z-50 flex w-58 items-start gap-2.5 border bg-popover py-2.5 pr-2 pl-3 text-sm text-popover-foreground shadow-[0_8px_24px_rgb(0_0_0/.35)]",
        leaving
          ? "animate-out duration-exit fill-mode-forwards fade-out-0"
          : "animate-in duration-150 ease-out fade-in-0 slide-in-from-bottom-1",
      )}
    >
      <Hourglass className="mt-0.5 size-4 shrink-0 text-link" strokeWidth={1.75} aria-hidden />
      <div role="status" className="flex min-w-0 flex-1 flex-col gap-0.5">
        {/* The count is for the eyes: read aloud, it would be spoken again every second. */}
        <p aria-hidden className="font-semibold tabular-nums">
          {left > 0 ? `Too many requests: try again in ${left} s` : "You can try again now"}
        </p>
        <p className="sr-only">{left > 0 ? RATE_LIMITED : "You can try again now."}</p>
        <p className="text-xs text-pretty text-muted-foreground">
          {left > 0
            ? "Lists catch up on their own. What you pressed didn't happen: press it again then."
            : "Anything that didn't go through can be pressed again."}
        </p>
      </div>
      <Tooltip>
        <TooltipTrigger asChild>
          <Button variant="ghost" size="icon-xs" onClick={() => setLeavingFor(until)} aria-label="Dismiss">
            <X strokeWidth={1.75} />
          </Button>
        </TooltipTrigger>
        <TooltipContent side="top">Dismiss</TooltipContent>
      </Tooltip>
    </div>
  );
}
