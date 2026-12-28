"use client";

import {
  Bot,
  Brain,
  ChevronRight,
  FilePen,
  FileSearch,
  FileText,
  FolderOpen,
  Presentation,
  Globe,
  ListTodo,
  LoaderCircle,
  PackageSearch,
  PencilLine,
  Search,
  SquareTerminal,
  TextSearch,
  Wrench,
} from "lucide-react";

import { ApprovalCard, ApprovalOutcome, settledFrom } from "@/components/chat/approval-card";
import { ImageThumbnails } from "@/components/chat/image-thumbnails";
import { MemoryChange } from "@/components/chat/memory-cues";
import { OutputCards } from "@/components/chat/output-card";
import { SubagentCallView } from "@/components/chat/subagent-call";
import { Collapsible, CollapsibleContent, CollapsibleTrigger } from "@/components/ui/collapsible";
import type { ApprovalDecision, ApprovalEnd, ApprovalRequest, ToolCall, ToolResultMessage } from "@/lib/api/client";
import { filesOf, imagesOf, textOf } from "@/lib/api/content";
import type { ToolDetails } from "@/lib/api/use-agent-run";
import { cn } from "@/lib/utils";

const icons: Record<string, typeof Wrench> = {
  read: FileText,
  write: PencilLine,
  edit: FilePen,
  bash: SquareTerminal,
  grep: Search,
  find: FileSearch,
  ls: FolderOpen,
  todo: ListTodo,
  tool_search: PackageSearch,
  web_fetch: Globe,
  web_search: TextSearch,
  subagent: Bot,
  show_file: Presentation,
  memory: Brain,
};

// How many tools a `tool_search` result loaded (ADR-048), or null for any other result.
function loadedCount(name: string, result: ToolResultMessage | undefined): number | null {
  const loaded = result?.details?.loaded;
  return name === "tool_search" && !result?.is_error && Array.isArray(loaded) ? loaded.length : null;
}

// The icon for a tool by name, with a wrench for tools we don't know.
export function ToolIcon({ name, className }: { name: string; className?: string }) {
  const Icon = icons[name] ?? Wrench;
  return <Icon className={className} />;
}

/** How a call ended: "skipped" when the user (or no answer in time) refused it, "refused" when its agent may not use the tool. */
type CallEnd = "done" | "failed" | "skipped" | "refused";

/** How a call ended, from its saved result, or null while it has none. */
export function callEnd(result: ToolResultMessage | undefined): CallEnd | null {
  if (!result) return null;
  if (!result.is_error) return "done";
  // A call to a tool the chat's agent doesn't have, refused by the server (ADR-059 §3): it never ran.
  if (result.details?.refused === "not_allowed") return "refused";
  const settled = settledFrom(result.details)?.outcome;
  return settled === "deny" || settled === "timeout" ? "skipped" : "failed";
}

/** The one argument that best says what a call did: the shell command, the search pattern, the path or the page. */
export function toolSummary(call: ToolCall): string | null {
  for (const key of ["command", "pattern", "path", "url"]) {
    const value = call.arguments[key];
    if (typeof value === "string") return value;
  }
  return null;
}

/** One tool call: the question if it waits for the user (ADR-039), its live output while it runs, then its result (collapsed by default). */
export function ToolCallView({
  call,
  result,
  pending,
  liveOutput,
  liveDetails,
  unfinished = false,
  approval,
  outcome,
  onAnswer,
  defaultOpen = false,
  className,
}: {
  call: ToolCall;
  result: ToolResultMessage | undefined;
  pending: boolean;
  liveOutput?: string;
  /** The facts of the latest live update, e.g. a subagent's progress (ADR-052). */
  liveDetails?: ToolDetails;
  /** The run ended (stopped or interrupted) before this call returned, so it never will. */
  unfinished?: boolean;
  /** The open question, when it is this call's. */
  approval?: ApprovalRequest;
  /** How this call's question was settled in this run. */
  outcome?: ApprovalEnd;
  onAnswer?: (decision: ApprovalDecision, note?: string) => Promise<void>;
  /** Starts with its output showing: the only call of an opened group (ADR-105). */
  defaultOpen?: boolean;
  className?: string;
}) {
  // A subagent's card shows the child's progress and links to its chat (ADR-052); it never asks the user itself.
  if (call.name === "subagent") {
    return <SubagentCallView call={call} result={result} pending={pending} liveDetails={liveDetails} unfinished={unfinished} />;
  }
  // What a call is about, shown next to the tool's name: the command, the file, the page, or what `tool_search` or
  // `web_search` looked for. An open question spells it out itself.
  const summary = approval ? null : toolSummary(call);
  const searches = call.name === "tool_search" || call.name === "web_search";
  const query = searches && typeof call.arguments.query === "string" ? call.arguments.query : null;
  // What a `memory` call saves, so the approval question and the running call say it before the result does.
  const remembering = call.name === "memory" && typeof call.arguments.content === "string" ? call.arguments.content : null;
  const loaded = loadedCount(call.name, result);
  const output = result ? textOf(result.content) : "";
  const images = result ? imagesOf(result.content) : [];
  // Files the model showed the user (ADR-056) stay outside the fold: they are the point of the call.
  const files = result ? filesOf(result.content) : [];
  const failed = result?.is_error ?? false;
  // Live while the run streams; afterwards from the saved result, so a reload still says the user skipped it.
  const settled = outcome ?? settledFrom(result?.details);
  const end = callEnd(result);
  const refusedBy = end === "refused" ? String(result?.details?.agent ?? "this agent") : null;

  return (
    <Collapsible defaultOpen={defaultOpen} className={cn("rounded-lg border bg-card text-sm", className)}>
      <CollapsibleTrigger
        disabled={!result}
        className="group flex min-h-9 w-full items-center gap-2 px-3 py-1.5 text-left disabled:cursor-default"
      >
        <ToolIcon name={call.name} className="size-4 shrink-0 text-muted-foreground" />
        <span className="font-medium">{call.name}</span>
        {summary && <span className="truncate font-mono text-xs text-muted-foreground">{summary}</span>}
        {query && <span className="truncate text-xs text-muted-foreground">“{query}”</span>}
        {remembering && !result && <span className="truncate text-xs text-muted-foreground">“{remembering}”</span>}
        <span className="ml-auto flex shrink-0 items-center gap-2">
          {approval ? (
            <span className="font-mono text-[10.5px] tracking-[0.06em] text-link uppercase">Waiting for you</span>
          ) : (
            pending && <LoaderCircle className="size-4 animate-spin text-muted-foreground" aria-label="Running" />
          )}
          {failed && (
            <span className="font-mono text-[10.5px] tracking-[0.06em] text-destructive uppercase">
              {refusedBy ? "Not allowed" : end === "skipped" ? "Not run" : "Failed"}
            </span>
          )}
          {loaded !== null && (
            <span className="font-mono text-[10.5px] tracking-[0.06em] text-muted-foreground uppercase tabular-nums">
              {loaded === 0 ? "No match" : `${loaded} loaded`}
            </span>
          )}
          {result && (
            <ChevronRight className="size-4 text-muted-foreground transition-transform group-data-[state=open]:rotate-90" />
          )}
        </span>
      </CollapsibleTrigger>
      {approval && onAnswer && <ApprovalCard request={approval} onAnswer={onAnswer} />}
      {settled && !approval && <ApprovalOutcome outcome={settled} />}
      {refusedBy && (
        <p className="border-t px-3 py-1.5 text-xs text-pretty text-muted-foreground">
          Not run: {refusedBy} isn&apos;t allowed to use {call.name}. Add it on the Agents page if it should be.
        </p>
      )}
      {call.name === "memory" && !failed && <MemoryChange details={result?.details} />}
      <OutputCards files={files} className="border-t p-2" />
      {pending && liveOutput && (
        // column-reverse keeps the view pinned to the newest line as output grows, with no scroll code.
        <div className="flex max-h-60 flex-col-reverse overflow-auto border-t">
          <pre className="px-3 py-2 font-mono text-xs whitespace-pre-wrap text-muted-foreground">{liveOutput}</pre>
        </div>
      )}
      <CollapsibleContent>
        <pre
          className={cn(
            "max-h-80 overflow-auto border-t px-3 py-2 font-mono text-xs whitespace-pre-wrap",
            failed ? "text-destructive" : "text-muted-foreground",
          )}
        >
          {output || "(no output)"}
        </pre>
        <ImageThumbnails images={images} className="border-t px-3 py-2" />
      </CollapsibleContent>
    </Collapsible>
  );
}
