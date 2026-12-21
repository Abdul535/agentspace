"use client";

import { AlertTriangle, Check, ChevronRight, Circle, LoaderCircle, X } from "lucide-react";
import { useState } from "react";

import { Collapsible, CollapsibleContent, CollapsibleTrigger } from "@/components/ui/collapsible";
import { Tooltip, TooltipContent, TooltipTrigger } from "@/components/ui/tooltip";
import type { Message } from "@/lib/api/client";
import { currentTodo, type Todo, type TodoStatus, todoList } from "@/lib/todos";
import { DOCK_ENTER } from "@/lib/motion";
import { cn } from "@/lib/utils";

const statusLabel: Record<TodoStatus, string> = {
  pending: "To do",
  in_progress: "In progress",
  completed: "Done",
  cancelled: "Cancelled",
};

/** The agent's task list for long jobs (ADR-042), docked above the composer; absent until the agent writes one. */
export function TodoPanel({ messages, running }: { messages: Message[]; running: boolean }) {
  const { todos, refused } = todoList(messages);
  const [open, setOpen] = useState(true);
  // No list, no panel: a chat the agent didn't plan shows nothing extra.
  if (todos.length === 0) return null;

  const done = todos.filter((t) => t.status === "completed" || t.status === "cancelled").length;
  const current = currentTodo(todos);
  // With no run going, an unfinished list isn't being worked on; say so rather than leave a spinner turning.
  const stopped = !running && current !== undefined;

  return (
    <Collapsible
      open={open}
      onOpenChange={setOpen}
      className={cn("mb-3 border bg-card text-sm", DOCK_ENTER)}
    >
      <div className="flex items-center bg-muted">
        <CollapsibleTrigger
          className="group flex min-h-9 min-w-0 flex-1 items-center gap-2 px-3 py-1.5 text-left"
          aria-label={open ? "Hide to-dos" : "Show to-dos"}
        >
          <span className="font-mono text-[10.5px] tracking-[0.06em] text-muted-foreground uppercase">To-dos</span>
          <span className="font-mono text-xs tabular-nums">
            {done}/{todos.length}
          </span>
          {/* Collapsed, the header still says what the agent is on. */}
          {!open && current && <span className="min-w-0 truncate text-muted-foreground">{current.content}</span>}
          <span className="ml-auto flex shrink-0 items-center gap-2">
            {stopped && (
              <span className="font-mono text-[10.5px] tracking-[0.06em] text-muted-foreground uppercase">
                Stopped
              </span>
            )}
            {!current && (
              <span className="font-mono text-[10.5px] tracking-[0.06em] text-link uppercase">All done</span>
            )}
            <ChevronRight className="size-4 text-muted-foreground transition-transform duration-150 group-data-[state=open]:rotate-90" />
          </span>
        </CollapsibleTrigger>
        {refused && <RefusedWarning reason={refused} />}
      </div>
      {/* The progress bar: the only yellow here, since it shows the active job. */}
      <div className="h-0.5 bg-border" aria-hidden>
        <div
          className="h-full origin-left bg-primary transition-transform duration-move ease-out motion-reduce:transition-none"
          style={{ transform: `scaleX(${done / todos.length})` }}
        />
      </div>
      <p className="sr-only" aria-live="polite">
        {done} of {todos.length} to-dos done{current ? `. Now: ${current.content}` : ""}
      </p>
      <CollapsibleContent>
        <ol className="flex max-h-40 flex-col overflow-y-auto py-1 sm:max-h-64">
          {todos.map((todo, index) => (
            <TodoRow key={index} todo={todo} running={running} />
          ))}
        </ol>
      </CollapsibleContent>
    </Collapsible>
  );
}

// One to-do: its status icon, a status word for screen readers, and the text, struck through when cancelled.
function TodoRow({ todo, running }: { todo: Todo; running: boolean }) {
  return (
    <li className="flex items-start gap-2 px-3 py-1">
      <StatusIcon status={todo.status} running={running} />
      <span className="sr-only">{statusLabel[todo.status]}: </span>
      <span
        className={cn(
          "min-w-0 flex-1 text-pretty break-words transition-colors duration-150",
          todo.status === "in_progress" && "font-medium text-foreground",
          todo.status === "pending" && "text-foreground",
          todo.status === "completed" && "text-muted-foreground",
          todo.status === "cancelled" && "text-muted-foreground line-through",
        )}
      >
        {todo.content}
      </span>
    </li>
  );
}

// One icon per status; the spinner only while a run is actually going.
function StatusIcon({ status, running }: { status: TodoStatus; running: boolean }) {
  const base = "mt-0.5 size-4 shrink-0";
  if (status === "completed") return <Check className={cn(base, "text-link")} aria-hidden />;
  if (status === "cancelled") return <X className={cn(base, "text-muted-foreground")} aria-hidden />;
  if (status === "in_progress") {
    return running ? (
      <LoaderCircle className={cn(base, "animate-spin text-foreground")} aria-hidden />
    ) : (
      <Circle className={cn(base, "fill-current text-foreground")} aria-hidden />
    );
  }
  return <Circle className={cn(base, "text-muted-foreground")} aria-hidden />;
}

// The agent's latest update didn't pass the server's limits; the list shown is the last one that did.
function RefusedWarning({ reason }: { reason: string }) {
  return (
    <Tooltip>
      <TooltipTrigger asChild>
        <button
          type="button"
          className="flex size-9 shrink-0 items-center justify-center text-destructive"
          aria-label="The agent's last update to this list was refused"
        >
          <AlertTriangle className="size-4" />
        </button>
      </TooltipTrigger>
      <TooltipContent side="top" className="max-w-72 text-pretty">
        The agent&apos;s last update to this list was refused ({reason}). It shows the last list that was accepted;
        the agent was told and can try again.
      </TooltipContent>
    </Tooltip>
  );
}
