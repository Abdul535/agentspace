"use client";

import { Bot, Check, ChevronRight, CircleSlash, ExternalLink, LoaderCircle, RotateCw, Square, Terminal, X } from "lucide-react";
import Link from "next/link";
import { useEffect, useState } from "react";

import { Collapsible, CollapsibleContent, CollapsibleTrigger } from "@/components/ui/collapsible";
import { Tooltip, TooltipContent, TooltipTrigger } from "@/components/ui/tooltip";
import type { Task } from "@/lib/api/client";
import { useStopTask, useTasks } from "@/lib/api/queries";
import { DOCK_ENTER } from "@/lib/motion";
import { cn } from "@/lib/utils";

// How long a finished task stays in the panel after it ended; its result is in the chat by then.
const KEEP_ENDED_MS = 10 * 60 * 1000;

// The mono status label for each way a task can be.
const statusLabel: Record<Task["status"], string> = {
  running: "Running",
  done: "Done",
  failed: "Failed",
  stopped: "Stopped",
  timed_out: "Out of time",
  interrupted: "Interrupted",
};

/** The chat's background tasks (ADR-055), docked above the composer: live status, elapsed time, output and stop. */
export function TaskPanel({ sessionId }: { sessionId: string }) {
  const tasks = useTasks(sessionId);
  const [open, setOpen] = useState(true);
  const anyRunning = tasks.data?.some((t) => t.status === "running") ?? false;
  const now = useNow(anyRunning);

  // A chat that never started a task shows nothing, also while the first fetch is out: no flash of an empty box.
  if (tasks.isError && !tasks.data) return <LoadError onRetry={() => void tasks.refetch()} />;
  const shown = (tasks.data ?? []).filter(
    (t) => t.status === "running" || (t.ended_at && now - Date.parse(t.ended_at) < KEEP_ENDED_MS),
  );
  if (shown.length === 0) return null;
  const running = shown.filter((t) => t.status === "running").length;
  const ended = shown.length - running;

  return (
    <Collapsible
      open={open}
      onOpenChange={setOpen}
      className={cn("mb-3 border bg-card text-sm", DOCK_ENTER)}
    >
      <CollapsibleTrigger
        className="group flex min-h-9 w-full items-center gap-2 bg-muted px-3 py-1.5 text-left"
        aria-label={open ? "Hide background tasks" : "Show background tasks"}
      >
        <span className="font-mono text-[10.5px] tracking-[0.06em] text-muted-foreground uppercase">
          Background tasks
        </span>
        <span className="text-xs text-muted-foreground tabular-nums">
          {running > 0 && <span className="text-foreground">{running} running</span>}
          {running > 0 && ended > 0 && " · "}
          {ended > 0 && `${ended} finished`}
        </span>
        {/* A refetch failed while showing the last list: say it may be stale rather than look frozen. */}
        {tasks.isError && <span className="text-xs text-destructive">Not updating</span>}
        <ChevronRight className="ml-auto size-4 shrink-0 text-muted-foreground transition-transform duration-150 group-data-[state=open]:rotate-90" />
      </CollapsibleTrigger>
      <p className="sr-only" aria-live="polite">
        {running} background task{running === 1 ? "" : "s"} running
      </p>
      <CollapsibleContent>
        <ul className="flex max-h-56 flex-col divide-y overflow-y-auto sm:max-h-72">
          {shown.map((task) => (
            <TaskRow key={task.id} sessionId={sessionId} task={task} now={now} />
          ))}
        </ul>
        <p className="border-t px-3 py-1.5 text-xs text-pretty text-muted-foreground">
          Each result goes to the agent as a message when it ends; you can keep chatting meanwhile.
        </p>
      </CollapsibleContent>
    </Collapsible>
  );
}

// One background task: its label, status, time so far, a link to a subagent's chat, Stop, and its output folded away.
function TaskRow({ sessionId, task, now }: { sessionId: string; task: Task; now: number }) {
  const stop = useStopTask(sessionId);
  const running = task.status === "running";
  const tail = lastLines(running ? task.output_tail : (task.result ?? task.output_tail), 12);
  const end = task.ended_at ? Date.parse(task.ended_at) : now;
  const Icon = task.kind === "subagent" ? Bot : Terminal;

  return (
    <li>
      <Collapsible>
        <div className="flex items-center gap-2 px-3 py-1">
          <CollapsibleTrigger
            disabled={!tail}
            className="group flex min-h-8 min-w-0 flex-1 items-center gap-2 text-left disabled:cursor-default"
            aria-label={`${task.label}: ${statusLabel[task.status]}${tail ? ". Show output" : ""}`}
          >
            <ChevronRight
              className={cn(
                "size-3.5 shrink-0 text-muted-foreground transition-transform duration-150 group-data-[state=open]:rotate-90",
                !tail && "invisible",
              )}
            />
            <Icon className="size-4 shrink-0 text-muted-foreground" strokeWidth={1.75} aria-hidden />
            <span className="min-w-0 flex-1 truncate font-mono text-xs" title={task.label}>
              {task.label}
            </span>
          </CollapsibleTrigger>
          <StatusMark task={task} />
          <span className="w-14 shrink-0 text-right font-mono text-xs text-muted-foreground tabular-nums">
            {duration(end - Date.parse(task.started_at))}
          </span>
          {task.child_session_id && (
            <Tooltip>
              <TooltipTrigger asChild>
                <Link
                  href={`/sessions/${task.child_session_id}`}
                  className="flex size-8 shrink-0 items-center justify-center text-muted-foreground transition-colors duration-150 hover:text-foreground"
                  aria-label="Open the subagent's chat"
                >
                  <ExternalLink className="size-4" strokeWidth={1.75} />
                </Link>
              </TooltipTrigger>
              <TooltipContent side="top">Open the subagent&apos;s chat, to watch it or answer its questions</TooltipContent>
            </Tooltip>
          )}
          {running && (
            <Tooltip>
              <TooltipTrigger asChild>
                <button
                  type="button"
                  onClick={() => stop.mutate(task.id)}
                  disabled={stop.isPending}
                  aria-label={stop.isPending ? "Stopping the task" : "Stop the task"}
                  className="pressable flex size-8 shrink-0 items-center justify-center text-muted-foreground hover:text-destructive disabled:hover:text-muted-foreground"
                >
                  {stop.isPending ? (
                    <LoaderCircle className="size-4 animate-spin" strokeWidth={1.75} />
                  ) : (
                    <Square className="size-3.5" strokeWidth={1.75} />
                  )}
                </button>
              </TooltipTrigger>
              <TooltipContent side="top" className="max-w-64 text-pretty">
                {stop.isPending
                  ? "Stopping…"
                  : "Stop this task. The agent hears it was stopped with your next message; it won't start on its own."}
              </TooltipContent>
            </Tooltip>
          )}
        </div>
        {stop.isError && (
          <p role="alert" className="px-3 pb-1.5 text-xs text-destructive">
            Couldn&apos;t stop it: {stop.error.message}
          </p>
        )}
        <CollapsibleContent>
          <pre className="mx-3 mb-2 max-h-48 overflow-auto border border-dashed border-input bg-background px-2 py-1.5 font-mono text-[11.5px] whitespace-pre-wrap text-muted-foreground">
            {tail}
          </pre>
        </CollapsibleContent>
      </Collapsible>
    </li>
  );
}

// The status on a row's right: a spinner while it runs, then how it ended.
function StatusMark({ task }: { task: Task }) {
  const label = statusLabel[task.status];
  const style = "font-mono text-[10.5px] tracking-[0.06em] uppercase";
  if (task.status === "running") {
    return (
      <span className={cn(style, "flex shrink-0 items-center gap-1 text-foreground")}>
        <LoaderCircle className="size-3.5 animate-spin" strokeWidth={1.75} aria-hidden />
        {label}
      </span>
    );
  }
  const Mark = task.status === "done" ? Check : task.status === "stopped" ? CircleSlash : X;
  const color =
    task.status === "done" ? "text-link" : task.status === "stopped" ? "text-muted-foreground" : "text-destructive";
  return (
    <span className={cn(style, "flex shrink-0 items-center gap-1", color)}>
      <Mark className="size-3.5" strokeWidth={1.75} aria-hidden />
      {label}
    </span>
  );
}

// The list couldn't be fetched at all: say so, with a way to try again.
function LoadError({ onRetry }: { onRetry: () => void }) {
  return (
    <div role="alert" className="mb-3 flex items-center gap-2 border bg-card px-3 py-1.5 text-xs text-muted-foreground">
      <X className="size-4 shrink-0 text-destructive" strokeWidth={1.75} aria-hidden />
      Couldn&apos;t load this chat&apos;s background tasks.
      <button
        type="button"
        onClick={onRetry}
        className="ml-auto flex min-h-8 items-center gap-1 px-2 text-foreground transition-colors duration-150 hover:bg-accent"
      >
        <RotateCw className="size-3.5" strokeWidth={1.75} aria-hidden />
        Retry
      </button>
    </div>
  );
}

// The current time, ticking every second while `live`, so elapsed times count up.
function useNow(live: boolean): number {
  const [now, setNow] = useState(() => Date.now());
  useEffect(() => {
    if (!live) return;
    const timer = setInterval(() => setNow(Date.now()), 1000);
    return () => clearInterval(timer);
  }, [live]);
  return now;
}

// A duration as `45s` or `3m 05s`.
function duration(ms: number): string {
  const seconds = Math.max(0, Math.floor(ms / 1000));
  if (seconds < 60) return `${seconds}s`;
  return `${Math.floor(seconds / 60)}m ${String(seconds % 60).padStart(2, "0")}s`;
}

// The last `count` lines of `text`, trimmed.
function lastLines(text: string, count: number): string {
  return text.trimEnd().split("\n").slice(-count).join("\n");
}
