"use client";

import { Check, ChevronRight, Circle, CircleSlash, ListChecks, LoaderCircle, Play, X } from "lucide-react";
import { useState } from "react";

import { Button } from "@/components/ui/button";
import { Collapsible, CollapsibleContent, CollapsibleTrigger } from "@/components/ui/collapsible";
import { Tooltip, TooltipContent, TooltipTrigger } from "@/components/ui/tooltip";
import type { PlaybookStepMessage } from "@/lib/api/client";
import type { PlaybookProgress, StepState } from "@/lib/playbooks";
import { cn } from "@/lib/utils";

// Each step state's icon and words, for the strip and screen readers.
const STATE: Record<StepState, { label: string; icon: React.ReactNode }> = {
  done: { label: "Done", icon: <Check className="size-3.5 text-link" strokeWidth={2} /> },
  running: { label: "Running", icon: <LoaderCircle className="size-3.5 animate-spin" strokeWidth={1.75} /> },
  failed: { label: "Failed", icon: <X className="size-3.5 text-destructive" strokeWidth={2} /> },
  stopped: { label: "Stopped", icon: <CircleSlash className="size-3.5 text-muted-foreground" strokeWidth={1.75} /> },
  waiting: { label: "Waiting", icon: <Circle className="size-3 text-muted-foreground" strokeWidth={1.75} /> },
  skipped: { label: "Not run", icon: <Circle className="size-3 text-muted-foreground/50" strokeWidth={1.75} /> },
};

/** The chat's playbook, docked above the composer: every step and its state, with Resume when it stopped short. */
export function PlaybookProgressStrip({
  progress,
  blockedReason,
  onResume,
}: {
  progress: PlaybookProgress;
  /** Why Resume can't be pressed now (a missing key), or null. */
  blockedReason: string | null;
  onResume: () => void;
}) {
  const [open, setOpen] = useState(true);
  const done = progress.steps.filter((s) => s.state === "done").length;
  const total = progress.steps.length;
  const summary = progress.finished
    ? `Finished · ${total} step${total === 1 ? "" : "s"}`
    : progress.reason ?? `Step ${progress.current + 1} of ${total}`;

  return (
    <Collapsible
      open={open}
      onOpenChange={setOpen}
      className="mb-3 border bg-card text-sm motion-safe:animate-in motion-safe:fade-in motion-safe:slide-in-from-bottom-1 motion-safe:duration-200"
    >
      <div className="flex min-h-9 items-center gap-2 bg-muted px-3 py-1.5">
        <CollapsibleTrigger
          className="group flex min-w-0 flex-1 items-center gap-2 text-left"
          aria-label={open ? "Hide playbook steps" : "Show playbook steps"}
        >
          <ListChecks className="size-4 shrink-0 text-muted-foreground" strokeWidth={1.75} />
          <span className="font-mono text-[10.5px] tracking-[0.06em] text-muted-foreground uppercase">Playbook</span>
          <span className="truncate font-mono text-xs font-semibold">{progress.name}</span>
          <span
            className={cn(
              "truncate text-xs tabular-nums",
              progress.steps[progress.current]?.state === "failed" ? "text-destructive" : "text-muted-foreground",
            )}
          >
            {summary}
          </span>
          <ChevronRight className="ml-auto size-4 shrink-0 text-muted-foreground transition-transform duration-150 group-data-[state=open]:rotate-90" />
        </CollapsibleTrigger>
        {progress.resumable && (
          <Tooltip>
            <TooltipTrigger asChild>
              <span tabIndex={blockedReason ? 0 : undefined}>
                <Button size="sm" variant="outline" disabled={blockedReason !== null} onClick={onResume}>
                  <Play data-icon="inline-start" />
                  Resume
                </Button>
              </span>
            </TooltipTrigger>
            <TooltipContent side="top">
              {blockedReason ??
                (progress.steps[progress.current]?.state === "done"
                  ? `Send step ${progress.current + 2} and carry on`
                  : `Ask step ${progress.current + 1} again, then carry on`)}
            </TooltipContent>
          </Tooltip>
        )}
      </div>
      <CollapsibleContent>
        <ol className="flex flex-col py-1" aria-label={`${done} of ${total} steps done`}>
          {progress.steps.map((step, index) => (
            <li
              key={index}
              className={cn(
                "flex items-center gap-2.5 px-3 py-1 text-xs",
                step.state === "running" && "shadow-[inset_2px_0_0_var(--primary)]",
                (step.state === "waiting" || step.state === "skipped") && "text-muted-foreground",
              )}
            >
              <span className="flex size-4 shrink-0 items-center justify-center" aria-hidden>
                {STATE[step.state].icon}
              </span>
              <span className="w-5 shrink-0 font-mono text-muted-foreground tabular-nums">{index + 1}</span>
              <span className="min-w-0 truncate">{step.title}</span>
              {step.source !== progress.name && (
                <span className="shrink-0 font-mono text-[10.5px] text-muted-foreground">from {step.source}</span>
              )}
              <span className="sr-only">{STATE[step.state].label}</span>
              <span
                className={cn(
                  "ml-auto shrink-0 font-mono text-[10.5px] tracking-[0.06em] uppercase",
                  step.state === "failed" ? "text-destructive" : "text-muted-foreground",
                )}
                aria-hidden
              >
                {STATE[step.state].label}
              </span>
            </li>
          ))}
        </ol>
      </CollapsibleContent>
    </Collapsible>
  );
}

/** A playbook step in the transcript: a marked header with its place and title, then the prompt that was sent. */
export function PlaybookStepHeader({ message }: { message: PlaybookStepMessage }) {
  return (
    <div className="flex flex-col border border-dashed border-input bg-card text-sm">
      <div className="flex items-center gap-2 border-b border-dashed border-input bg-muted px-3 py-1.5">
        <ListChecks className="size-4 shrink-0 text-muted-foreground" strokeWidth={1.75} />
        <span className="font-mono text-[10.5px] tracking-[0.06em] text-muted-foreground uppercase tabular-nums">
          Step {message.index + 1} of {message.total}
        </span>
        <span className="min-w-0 truncate font-semibold">{message.title}</span>
        <span className="ml-auto shrink-0 font-mono text-[10.5px] text-muted-foreground">
          {message.source === message.playbook ? message.playbook : `${message.source}, in ${message.playbook}`}
        </span>
      </div>
      <p className="px-3 py-2 text-pretty whitespace-pre-wrap">{message.prompt}</p>
      {message.tools && (
        <p className="border-t border-dashed border-input px-3 py-1 font-mono text-[10.5px] text-muted-foreground">
          Tools: {message.tools.length ? message.tools.join(", ") : "none"}
        </p>
      )}
    </div>
  );
}
