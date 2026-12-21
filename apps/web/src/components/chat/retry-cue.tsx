"use client";

import { RotateCw } from "lucide-react";
import { useEffect, useState } from "react";

import type { AutoRetry } from "@/lib/api/client";

// When the wait ends by this browser's clock: the server's `retry_at`, but never later than the delay from when
// this tab got the event, so a browser clock running behind can't stretch the countdown.
function useDeadline(retry: AutoRetry): number {
  const [deadline] = useState(() => Math.min(Date.parse(retry.retry_at), Date.now() + retry.delay_seconds * 1000));
  return deadline;
}

// Whole seconds until `deadline`, ticking; 0 once it has passed.
function useSecondsLeft(deadline: number): number {
  const [now, setNow] = useState(() => Date.now());
  // An effect, not a query: it only ticks a clock for the display.
  useEffect(() => {
    const timer = setInterval(() => setNow(Date.now()), 250);
    return () => clearInterval(timer);
  }, []);
  return Math.max(0, Math.ceil((deadline - now) / 1000));
}

/** The run's failed reply is tried again (ADR-049): how long until the next try, which try it is, and why. */
export function RetryCue({ retry }: { retry: AutoRetry }) {
  // Keyed by try, so each new retry starts its own countdown.
  return <Countdown key={retry.attempt} retry={retry} />;
}

// The cue itself: seconds to the next try, which try it is, and why the last one failed.
function Countdown({ retry }: { retry: AutoRetry }) {
  const left = useSecondsLeft(useDeadline(retry));
  const tries = `try ${retry.attempt} of ${retry.max_attempts}`;
  return (
    <div role="status" className="mb-3 flex flex-col gap-0.5 border px-3 py-2 text-sm">
      <p className="flex items-center gap-2 tabular-nums">
        <RotateCw
          className={left === 0 ? "size-4 shrink-0 animate-spin text-link" : "size-4 shrink-0 text-link"}
          strokeWidth={1.75}
          aria-hidden
        />
        {left > 0 ? `Retrying in ${left} s (${tries})` : `Retrying now (${tries})…`}
      </p>
      <p className="line-clamp-2 pl-6 text-xs text-pretty break-words text-muted-foreground">
        The last try failed: {retry.error_message.replace(/\.$/, "")}. It retries on its own; Stop cancels it.
      </p>
    </div>
  );
}
