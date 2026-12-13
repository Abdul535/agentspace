"use client";

import { LoaderCircle, ShieldCheck, Undo2 } from "lucide-react";
import { useState } from "react";

import { Button } from "@/components/ui/button";
import { Popover, PopoverContent, PopoverTrigger } from "@/components/ui/popover";
import { Tooltip, TooltipContent, TooltipTrigger } from "@/components/ui/tooltip";
import { useUpdateSession } from "@/lib/api/queries";

/** The tools this session runs without asking (ADR-039), each with a way to make it ask again. Hidden when none. */
export function AllowedTools({
  sessionId,
  allowed,
  running,
}: {
  sessionId: string;
  allowed: string[];
  running: boolean;
}) {
  const [open, setOpen] = useState(false);
  const update = useUpdateSession(sessionId);
  if (allowed.length === 0) return null;

  // The API refuses changes mid-run: the run read the list when it started.
  const blocked = running ? "Wait for the run to finish to change this" : null;
  const removing = update.isPending ? update.variables.allowed_tools : undefined;

  function askAgain(tool: string) {
    update.mutate(
      { allowed_tools: allowed.filter((t) => t !== tool) },
      { onSuccess: (session) => session.allowed_tools.length === 0 && setOpen(false) },
    );
  }

  return (
    <Popover open={open} onOpenChange={setOpen}>
      <PopoverTrigger asChild>
        <Button variant="ghost" size="sm" aria-label={`${allowed.length} ${allowed.length === 1 ? "tool runs" : "tools run"} without asking`}>
          <ShieldCheck />
          <span className="tabular-nums">{allowed.length}</span>
        </Button>
      </PopoverTrigger>
      <PopoverContent align="end" className="w-72 p-0">
        <p className="border-b px-3 py-2 text-xs text-pretty text-muted-foreground">
          These tools run in this session without asking you first.
        </p>
        <ul className="flex flex-col">
          {allowed.map((tool) => (
            <li key={tool} className="flex items-center gap-2 px-3 py-1.5 text-sm">
              <span className="min-w-0 flex-1 truncate font-mono text-xs">{tool}</span>
              <Tooltip>
                {/* A span keeps the tooltip working: a disabled button gets no hover events. */}
                <TooltipTrigger asChild>
                  <span tabIndex={blocked ? 0 : undefined}>
                    <Button
                      variant="ghost"
                      size="sm"
                      disabled={blocked !== null || update.isPending}
                      aria-describedby={blocked ? `ask-again-${tool}` : undefined}
                      onClick={() => askAgain(tool)}
                    >
                      {removing && !removing.includes(tool) ? <LoaderCircle className="animate-spin" /> : <Undo2 />}
                      Ask again
                    </Button>
                  </span>
                </TooltipTrigger>
                <TooltipContent side="bottom" id={blocked ? `ask-again-${tool}` : undefined}>
                  {blocked ?? `Ask before each ${tool} call again, from the next run`}
                </TooltipContent>
              </Tooltip>
            </li>
          ))}
        </ul>
        {update.isError && <p className="px-3 pb-2 text-xs text-destructive">{update.error.message}</p>}
      </PopoverContent>
    </Popover>
  );
}
