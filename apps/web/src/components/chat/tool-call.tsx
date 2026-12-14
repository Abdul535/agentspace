"use client";

import {
  AppWindow,
  Bot,
  ChevronRight,
  FilePen,
  FileSearch,
  FileText,
  FolderOpen,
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
import { ImagePreview, ImageThumbnails } from "@/components/chat/image-thumbnails";
import { SubagentCallView } from "@/components/chat/subagent-call";
import { Collapsible, CollapsibleContent, CollapsibleTrigger } from "@/components/ui/collapsible";
import type { ApprovalDecision, ApprovalEnd, ApprovalRequest, ToolCall, ToolResultMessage } from "@/lib/api/client";
import { imageSrc, imagesOf, textOf } from "@/lib/api/content";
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
  browser: AppWindow,
};

// What a `browser` call does, for its card (ADR-051): the action and its target ("open https://…", "click e5").
function browserAction(call: ToolCall): { action: string; target: string | null } | null {
  if (call.name !== "browser" || typeof call.arguments.action !== "string") return null;
  const { action, url, ref, key, direction } = call.arguments;
  const target = [url, ref, key, action === "scroll" ? (direction ?? "down") : null].find(
    (value): value is string => typeof value === "string",
  );
  return { action, target: target ?? null };
}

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
}) {
  // A subagent's card shows the child's progress and links to its chat (ADR-052); it never asks the user itself.
  if (call.name === "subagent") {
    return <SubagentCallView call={call} result={result} pending={pending} liveDetails={liveDetails} unfinished={unfinished} />;
  }
  // What a call is about, shown next to the tool's name: the file, the page `web_fetch` opens (ADR-045),
  // or what `tool_search` or `web_search` looked for.
  const path = typeof call.arguments.path === "string" ? call.arguments.path : null;
  const url = call.name === "web_fetch" && typeof call.arguments.url === "string" ? call.arguments.url : null;
  const searches = call.name === "tool_search" || call.name === "web_search";
  const query = searches && typeof call.arguments.query === "string" ? call.arguments.query : null;
  const loaded = loadedCount(call.name, result);
  const browser = browserAction(call);
  const output = result ? textOf(result.content) : "";
  const images = result ? imagesOf(result.content).map(imageSrc) : [];
  const failed = result?.is_error ?? false;
  // Live while the run streams; afterwards from the saved result, so a reload still says the user skipped it.
  const settled = outcome ?? settledFrom(result?.details);
  const skipped = settled?.outcome === "deny" || settled?.outcome === "timeout";

  return (
    <Collapsible className="rounded-lg border bg-card text-sm">
      <CollapsibleTrigger
        disabled={!result}
        className="group flex min-h-9 w-full items-center gap-2 px-3 py-1.5 text-left disabled:cursor-default"
      >
        <ToolIcon name={call.name} className="size-4 shrink-0 text-muted-foreground" />
        <span className="font-medium">{call.name}</span>
        {path && <span className="truncate font-mono text-xs text-muted-foreground">{path}</span>}
        {url && <span className="truncate font-mono text-xs text-muted-foreground">{url}</span>}
        {query && <span className="truncate text-xs text-muted-foreground">“{query}”</span>}
        {browser && (
          <span className="flex min-w-0 items-baseline gap-1.5">
            <span className="font-mono text-[10.5px] tracking-[0.06em] text-muted-foreground uppercase">
              {browser.action}
            </span>
            {browser.target && (
              <span className="truncate font-mono text-xs text-muted-foreground">{browser.target}</span>
            )}
          </span>
        )}
        <span className="ml-auto flex shrink-0 items-center gap-2">
          {approval ? (
            <span className="font-mono text-[10.5px] tracking-[0.06em] text-link uppercase">Waiting for you</span>
          ) : (
            pending && <LoaderCircle className="size-4 animate-spin text-muted-foreground" aria-label="Running" />
          )}
          {failed && <span className="text-xs text-destructive">{skipped ? "not run" : "failed"}</span>}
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
      {pending && liveOutput && (
        // column-reverse keeps the view pinned to the newest line as output grows, with no scroll code.
        <div className="flex max-h-60 flex-col-reverse overflow-auto border-t">
          <pre className="px-3 py-2 font-mono text-xs whitespace-pre-wrap text-muted-foreground">{liveOutput}</pre>
        </div>
      )}
      {/* A browser screenshot is the point of the call, so it shows without opening the card (ADR-051). */}
      {browser && images.length > 0 && (
        <ImagePreview
          src={images[0]}
          alt={`Screenshot of ${typeof result?.details?.title === "string" && result.details.title ? result.details.title : "the page"}`}
          caption={typeof result?.details?.url === "string" ? result.details.url : undefined}
          className="border-t px-3 py-2"
        />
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
        {!browser && <ImageThumbnails srcs={images} className="border-t px-3 py-2" />}
      </CollapsibleContent>
    </Collapsible>
  );
}
