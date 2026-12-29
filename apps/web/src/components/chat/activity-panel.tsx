"use client";

import { AlertCircle, Bot, Check, ChevronRight, CircleSlash, LoaderCircle, User, X } from "lucide-react";
import type { ReactNode } from "react";

import { ToolIcon, toolSummary } from "@/components/chat/tool-call";
import { Collapsible, CollapsibleContent, CollapsibleTrigger } from "@/components/ui/collapsible";
import type { Message, ToolCall, ToolResultMessage } from "@/lib/api/client";
import { imagesOf, textOf } from "@/lib/api/content";
import { cn } from "@/lib/utils";
import { ResizableAside } from "@/components/resizable-aside";

// null: no result and not running, e.g. the run was stopped before the tool ran.
type ToolStatus = "running" | "done" | "failed" | null;

// One row in the timeline: a message exchanged, a tool call made, a reply the user stopped or one that failed.
type Entry =
  // `who`: the group member it is about (ADR-110); the chat's one agent when left out.
  | { kind: "user" | "assistant"; text: string; who?: string }
  | { kind: "tool"; call: ToolCall; status: ToolStatus }
  | { kind: "stopped" | "error"; text: string; who?: string };

/** Right-hand timeline of every message exchanged and tool call made in the chat, or in its loaded part (ADR-077). */
export function ActivityPanel({
  messages,
  draft,
  pendingTools,
  loadedPart,
}: {
  messages: Message[];
  draft: string | null;
  pendingTools: Set<string>;
  /** Says how much of the chat the loaded messages are, while older ones aren't loaded. */
  loadedPart?: ReactNode;
}) {
  const entries = buildEntries(messages, draft, pendingTools);
  const toolCount = entries.filter((entry) => entry.kind === "tool").length;
  const messageCount = entries.length - toolCount;

  return (
    <ResizableAside panel="activity" id="activity-panel" className="hidden w-80 shrink-0 flex-col border-l bg-sidebar lg:flex">
      <header className="flex h-12 shrink-0 items-center gap-2 border-b px-4">
        <h2 className="text-sm font-medium">Activity</h2>
        <span className="ml-auto text-xs text-muted-foreground tabular-nums">
          {messageCount} {messageCount === 1 ? "message" : "messages"} · {toolCount}{" "}
          {toolCount === 1 ? "tool call" : "tool calls"}
        </span>
      </header>
      {loadedPart}
      {entries.length === 0 ? (
        <p className="p-4 text-sm text-pretty text-muted-foreground">Messages and tool calls will show up here.</p>
      ) : (
        <ol className="flex min-h-0 flex-1 flex-col gap-0.5 overflow-y-auto p-2">
          {entries.map((entry, index) => (
            // A tool call, the one row that opens, keeps its own key, so earlier messages loading above leave it as it was.
            <EntryRow key={entry.kind === "tool" ? entry.call.id : index} entry={entry} />
          ))}
        </ol>
      )}
    </ResizableAside>
  );
}

// One timeline row: a tool call folds open to its arguments; anything else is a label and two lines of its text.
function EntryRow({ entry }: { entry: Entry }) {
  if (entry.kind === "tool") {
    const summary = toolSummary(entry.call);
    const args = Object.entries(entry.call.arguments);
    return (
      <li>
        <Collapsible>
          <CollapsibleTrigger
            disabled={args.length === 0}
            className="group flex w-full items-start gap-2 rounded-md px-2 py-1.5 text-left text-sm transition-colors hover:bg-muted disabled:cursor-default disabled:hover:bg-transparent"
          >
            <ToolIcon name={entry.call.name} className="mt-0.5 size-4 shrink-0 text-muted-foreground" />
            <div className="min-w-0 flex-1">
              <p className="font-medium">{entry.call.name}</p>
              {summary && <p className="truncate font-mono text-xs text-muted-foreground">{summary}</p>}
            </div>
            <StatusIcon status={entry.status} />
            {args.length > 0 && (
              <ChevronRight className="mt-0.5 size-4 shrink-0 text-muted-foreground transition-transform group-data-[state=open]:rotate-90" />
            )}
          </CollapsibleTrigger>
          <CollapsibleContent>
            <dl className="mx-2 mb-1.5 flex flex-col gap-2 rounded-md border bg-card p-2">
              {args.map(([key, value]) => (
                <div key={key} className="flex flex-col gap-0.5">
                  <dt className="text-xs text-muted-foreground">{key}</dt>
                  <dd className="max-h-40 overflow-auto font-mono text-xs break-all whitespace-pre-wrap">
                    {formatArg(value)}
                  </dd>
                </div>
              ))}
            </dl>
          </CollapsibleContent>
        </Collapsible>
      </li>
    );
  }

  const Icon = { user: User, assistant: Bot, stopped: CircleSlash, error: AlertCircle }[entry.kind];
  const label = entry.who ?? { user: "You", assistant: "Agent", stopped: "Stopped", error: "Error" }[entry.kind];
  return (
    <li className="flex items-start gap-2 rounded-md px-2 py-1.5 text-sm">
      {/* A Stop the user pressed stays muted; only a failure is red. */}
      <Icon
        className={cn("mt-0.5 size-4 shrink-0", entry.kind === "error" ? "text-destructive" : "text-muted-foreground")}
      />
      <div className="min-w-0 flex-1">
        <p className="font-medium">{label}</p>
        <p className="line-clamp-2 text-xs text-pretty break-words text-muted-foreground">{entry.text}</p>
      </div>
    </li>
  );
}

// A tool call's status mark: spinning, failed or done; nothing for a call that never ran.
function StatusIcon({ status }: { status: ToolStatus }) {
  if (status === null) return null;
  if (status === "running") {
    return <LoaderCircle className="mt-0.5 size-4 shrink-0 animate-spin text-muted-foreground" aria-label="Running" />;
  }
  if (status === "failed") return <X className="mt-0.5 size-4 shrink-0 text-destructive" aria-label="Failed" />;
  return <Check className="mt-0.5 size-4 shrink-0 text-muted-foreground" aria-label="Done" />;
}

// Flattens the transcript into timeline rows; tool results become the status of their call, not rows of their own.
function buildEntries(messages: Message[], draft: string | null, pendingTools: Set<string>): Entry[] {
  const results = new Map<string, ToolResultMessage>();
  for (const message of messages) {
    if (message.role === "tool_result") results.set(message.tool_call_id, message);
  }

  const entries: Entry[] = [];
  for (const message of messages) {
    if (message.role === "user") {
      const images = imagesOf(message.content).length;
      // An image-only prompt still gets a line, so the panel shows that the user said something.
      const text = textOf(message.content) || (images === 1 ? "An image" : images ? `${images} images` : "");
      entries.push({ kind: "user", text });
    } else if (message.role === "member_turn") {
      const used = message.tools.length > 0 ? `Used ${message.tools.join(", ")}. ` : "";
      if (message.outcome === "said") entries.push({ kind: "assistant", who: message.name, text: used + message.text });
      else if (message.outcome === "passed") entries.push({ kind: "assistant", who: message.name, text: "Had nothing to add" });
      else if (message.outcome === "failed") entries.push({ kind: "error", who: message.name, text: message.reason ?? "Couldn't answer" });
      else entries.push({ kind: "stopped", who: message.name, text: "Stopped before it finished" });
    } else if (message.role === "assistant") {
      // A try that was retried (ADR-049) isn't what the agent did; the try that replaced it is.
      if (message.retried) continue;
      if (message.stop_reason === "aborted") {
        entries.push({ kind: "stopped", text: message.error_message ?? "Before the agent finished replying" });
        continue;
      }
      if (message.stop_reason === "error") {
        entries.push({ kind: "error", text: message.error_message ?? "The model request failed" });
        continue;
      }
      for (const block of message.content) {
        // The panel tracks what the agent did; its reasoning stays in the chat.
        if (block.type === "thinking") continue;
        if (block.type === "text") {
          if (block.text.trim()) entries.push({ kind: "assistant", text: block.text });
          continue;
        }
        const result = results.get(block.id);
        const status = result ? (result.is_error ? "failed" : "done") : pendingTools.has(block.id) ? "running" : null;
        entries.push({ kind: "tool", call: block, status });
      }
    }
  }
  if (draft) entries.push({ kind: "assistant", text: draft });
  return entries;
}

// Strings as-is so commands and file contents keep their line breaks; anything else as indented JSON.
function formatArg(value: unknown): string {
  return typeof value === "string" ? value : JSON.stringify(value, null, 2);
}
