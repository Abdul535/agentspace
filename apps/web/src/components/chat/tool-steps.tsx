"use client";

import { ChevronRight, LoaderCircle } from "lucide-react";
import type { ReactNode } from "react";

import { callEnd, ToolIcon } from "@/components/chat/tool-call";
import { Collapsible, CollapsibleContent, CollapsibleTrigger } from "@/components/ui/collapsible";
import type { ToolCall, ToolResultMessage } from "@/lib/api/client";
import { RELEASE_EVENT } from "@/lib/motion";

/**
 * Tool calls in a row as one line (ADR-105): which tools ran and how often, a spinner while the agent is on it, and
 * how many failed. Folded until the user opens it; `children` are the calls themselves.
 */
export function ToolSteps({
  calls,
  results,
  active,
  open,
  onOpenChange,
  children,
}: {
  calls: ToolCall[];
  results: Map<string, ToolResultMessage>;
  /** A call here is running, or the agent is working on what comes next. */
  active: boolean;
  open: boolean;
  onOpenChange: (open: boolean) => void;
  children: ReactNode;
}) {
  // Each tool once, in the order first used.
  const counts = new Map<string, number>();
  for (const call of calls) counts.set(call.name, (counts.get(call.name) ?? 0) + 1);
  const ends = calls.map((call) => callEnd(results.get(call.id)));
  const failed = ends.filter((end) => end === "failed").length;
  const notRun = ends.filter((end) => end === "skipped" || end === "refused").length;

  return (
    <Collapsible open={open} onOpenChange={onOpenChange} className="border border-dashed border-input bg-card text-sm">
      <CollapsibleTrigger
        // A chat at its bottom follows whatever grows, which would push this line off the top as its calls unfold.
        onClick={(event) => !open && event.currentTarget.dispatchEvent(new Event(RELEASE_EVENT, { bubbles: true }))}
        className="group flex min-h-9 w-full items-center gap-2 px-3 py-1.5 text-left transition-colors duration-150 hover:bg-accent"
      >
        {/* One tool shows its own icon, a mix the generic one. */}
        <ToolIcon name={counts.size === 1 ? calls[0].name : ""} className="size-4 shrink-0 text-muted-foreground" />
        <span className="truncate">
          <span className="sr-only">Tools used: </span>
          {[...counts].map(([name, count], index) => (
            <span key={name}>
              {index > 0 && <span className="text-muted-foreground"> · </span>}
              <span className="font-medium">{name}</span>
              {count > 1 && <span className="text-xs text-muted-foreground tabular-nums"> ×{count}</span>}
            </span>
          ))}
        </span>
        <span className="ml-auto flex shrink-0 items-center gap-2 font-mono text-[10.5px] tracking-[0.06em] uppercase tabular-nums">
          {failed > 0 && <span className="text-destructive">{failed} failed</span>}
          {notRun > 0 && <span className="text-muted-foreground">{notRun} not run</span>}
          {active && (
            <span role="status" aria-label="Working">
              <LoaderCircle className="size-4 animate-spin text-muted-foreground" aria-hidden />
            </span>
          )}
          <ChevronRight className="size-4 text-muted-foreground transition-transform group-data-[state=open]:rotate-90" />
        </span>
      </CollapsibleTrigger>
      <CollapsibleContent>
        <div className="divide-y border-t">{children}</div>
      </CollapsibleContent>
    </Collapsible>
  );
}
