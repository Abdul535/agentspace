"use client";

import { CircleAlert, RotateCw } from "lucide-react";

import { Button } from "@/components/ui/button";
import { cn } from "@/lib/utils";

// A list or page that failed to load: what failed and why, and a Retry that refetches it.
export function LoadError({
  what,
  error,
  onRetry,
  retrying = false,
  className,
}: {
  /** What was being loaded, as it reads after "Couldn't load": "your agents", "this skill". */
  what: string;
  error: Error;
  onRetry: () => void;
  /** While the retry is in flight; the button spins and can't be pressed twice. */
  retrying?: boolean;
  className?: string;
}) {
  return (
    <div
      role="alert"
      className={cn("flex flex-wrap items-center justify-between gap-x-3 gap-y-2 border px-3 py-2 text-sm", className)}
    >
      <span className="flex min-w-0 items-start gap-2 text-destructive">
        <CircleAlert className="mt-0.5 size-4 shrink-0" />
        <span className="min-w-0 text-pretty">
          Couldn&apos;t load {what}: {error.message}
        </span>
      </span>
      <Button size="sm" variant="outline" onClick={onRetry} disabled={retrying}>
        <RotateCw data-icon="inline-start" className={cn(retrying && "animate-spin")} />
        Retry
      </Button>
    </div>
  );
}
