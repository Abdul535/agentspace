"use client";

import { ArrowUpRight, Bot, ChevronRight, LoaderCircle } from "lucide-react";
import Link from "next/link";

import { ApprovalCard } from "@/components/chat/approval-card";
import { Button } from "@/components/ui/button";
import { Collapsible, CollapsibleContent, CollapsibleTrigger } from "@/components/ui/collapsible";
import { Tooltip, TooltipContent, TooltipTrigger } from "@/components/ui/tooltip";
import {
  type ApprovalDecision,
  type ApprovalRequest,
  api,
  errorMessage,
  type ToolCall,
  type ToolResultMessage,
} from "@/lib/api/client";
import { textOf } from "@/lib/api/content";
import type { ToolDetails } from "@/lib/api/use-agent-run";
import { cn } from "@/lib/utils";

// How a subagent is doing or how it ended (`SubagentStatus` in subagents.py), plus "refused" when none started.
type Status =
  | "starting"
  | "running"
  | "awaiting_approval"
  | "done"
  | "failed"
  | "stopped"
  | "timed_out"
  | "max_turns"
  | "interrupted"
  | "background"
  | "refused";

// The mono label on the card's right for each status.
const labels: Record<Status, string> = {
  starting: "Starting",
  running: "Working",
  awaiting_approval: "Waiting for you",
  done: "Done",
  failed: "Failed",
  stopped: "Stopped",
  timed_out: "Out of time",
  max_turns: "Out of turns",
  interrupted: "Interrupted",
  background: "In background",
  refused: "Not started",
};

// What the card reads from a subagent's live update or saved result (ADR-052); anything missing reads as unknown.
type Facts = {
  sessionId: string | null;
  status: Status | null;
  turns: number | null;
  activity: string | null;
  approval: ApprovalRequest | null;
  cost: number | null;
};

// The facts in a tool's `details`, checked field by field: they come from the server as untyped JSON.
export function subagentFacts(details: ToolDetails | null | undefined): Facts {
  const d = details ?? {};
  const cost = d.cost as { total?: unknown } | undefined;
  return {
    sessionId: typeof d.session_id === "string" ? d.session_id : null,
    status: typeof d.status === "string" && d.status in labels ? (d.status as Status) : null,
    turns: typeof d.turns === "number" ? d.turns : null,
    activity: typeof d.activity === "string" ? d.activity : null,
    approval: d.approval && typeof d.approval === "object" ? (d.approval as ApprovalRequest) : null,
    cost: typeof cost?.total === "number" ? cost.total : null,
  };
}

// Dollars with enough digits that a cheap subagent doesn't read as $0.00.
function dollars(amount: number): string {
  return `$${amount.toFixed(amount < 0.01 ? 4 : amount < 1 ? 3 : 2)}`;
}

// Answer the child's open question from the parent's card; a 409 means it was settled already, and the next update says how.
async function answerChild(sessionId: string, toolCallId: string, decision: ApprovalDecision, note?: string) {
  const { error, response } = await api.POST("/sessions/{session_id}/approvals/{tool_call_id}", {
    params: { path: { session_id: sessionId, tool_call_id: toolCallId } },
    body: { decision, note: note?.trim() || null },
  });
  if (!error || response.status === 409) return;
  throw new Error(errorMessage(error));
}

/** A `subagent` call (ADR-052): the task's label, the child's progress while it runs, its question if it has one, a link to its chat, and its answer. */
export function SubagentCallView({
  call,
  result,
  pending,
  liveDetails,
  unfinished = false,
}: {
  call: ToolCall;
  result: ToolResultMessage | undefined;
  pending: boolean;
  liveDetails?: ToolDetails;
  unfinished?: boolean;
}) {
  const label = typeof call.arguments.description === "string" ? call.arguments.description : "Subagent";
  // Saved facts win once the call is over; until then, the latest update.
  const facts = subagentFacts(result ? result.details : liveDetails);
  const status: Status | null =
    facts.status ?? (result?.is_error ? "failed" : result ? "done" : pending ? "starting" : unfinished ? "stopped" : null);
  const live = pending && !result;
  const failed = result?.is_error ?? false;
  const output = result ? textOf(result.content) : "";
  const progress = live ? liveLine(facts, status) : null;

  return (
    <Collapsible className="border border-dashed border-input bg-card text-sm">
      <div className="flex min-h-9 items-center gap-2 px-3 py-1.5">
        <CollapsibleTrigger
          disabled={!result}
          className="group flex min-w-0 flex-1 items-center gap-2 text-left disabled:cursor-default"
        >
          <Bot className="size-4 shrink-0 text-muted-foreground" aria-hidden />
          <span className="font-medium">subagent</span>
          <span className="truncate text-xs text-muted-foreground">{label}</span>
          <span className="ml-auto flex shrink-0 items-center gap-2">
            {live && status !== "awaiting_approval" && (
              <LoaderCircle className="size-4 animate-spin text-muted-foreground" aria-hidden />
            )}
            {status && (
              <span
                className={cn(
                  "font-mono text-[10.5px] tracking-[0.06em] uppercase",
                  status === "awaiting_approval" || status === "done"
                    ? "text-link"
                    : failed
                      ? "text-destructive"
                      : "text-muted-foreground",
                )}
              >
                {labels[status]}
              </span>
            )}
            {result && (
              <ChevronRight className="size-4 text-muted-foreground transition-transform group-data-[state=open]:rotate-90" />
            )}
          </span>
        </CollapsibleTrigger>
        <OpenChat sessionId={facts.sessionId} refused={status === "refused"} unfinished={unfinished} />
      </div>
      {progress && (
        <p role="status" className="border-t px-3 py-1.5 text-xs text-muted-foreground tabular-nums">
          {progress}
        </p>
      )}
      {live && facts.approval && facts.sessionId && (
        <ApprovalCard
          request={facts.approval}
          // "Always" lands on the subagent's own chat, not this one: this chat keeps asking.
          alwaysScope="for this subagent"
          onAnswer={(decision, note) =>
            answerChild(facts.sessionId as string, facts.approval!.tool_call_id, decision, note)
          }
        />
      )}
      {/* The parent's run ended mid-call, so no answer came back; its Stop also stopped the child. */}
      {unfinished && !result && (
        <p className="border-t px-3 py-1.5 text-xs text-pretty text-muted-foreground">
          The chat stopped before the subagent finished, so no answer came back.
        </p>
      )}
      {/* Failures say why without a click: the parent's next step depends on it. */}
      {failed && <p className="border-t px-3 py-1.5 text-xs text-pretty text-destructive">{firstLine(output)}</p>}
      {result && !failed && facts.turns !== null && (
        <p className="border-t px-3 py-1.5 font-mono text-[10.5px] tracking-[0.06em] text-muted-foreground uppercase tabular-nums">
          {facts.turns} {facts.turns === 1 ? "turn" : "turns"}
          {facts.cost !== null && facts.cost > 0 && ` · ${dollars(facts.cost)}`}
        </p>
      )}
      <CollapsibleContent>
        <pre
          className={cn(
            "max-h-80 overflow-auto border-t px-3 py-2 font-mono text-xs whitespace-pre-wrap",
            failed ? "text-destructive" : "text-muted-foreground",
          )}
        >
          {output || "(no answer)"}
        </pre>
      </CollapsibleContent>
    </Collapsible>
  );
}

// The one line under a running subagent: what it is doing, how far it got and what it cost so far.
function liveLine(facts: Facts, status: Status | null): string {
  if (status === "awaiting_approval") {
    return `The subagent wants to run ${facts.approval?.tool_name ?? "a tool"}. Answer here or in its chat.`;
  }
  if (status === "starting" || facts.turns === null || facts.turns === 0) return "Starting the subagent…";
  const doing = facts.activity ? `Running ${facts.activity}` : "Thinking";
  const cost = facts.cost !== null && facts.cost > 0 ? ` · ${dollars(facts.cost)} so far` : "";
  return `${doing} · turn ${facts.turns}${cost}`;
}

// The first line of an error result, which says what went wrong; the rest is behind the chevron.
function firstLine(text: string): string {
  return text.split("\n")[0] || "The subagent failed.";
}

// The link to the child's chat; disabled, with why, until the child exists (or when it never will).
function OpenChat({
  sessionId,
  refused,
  unfinished,
}: {
  sessionId: string | null;
  refused: boolean;
  unfinished: boolean;
}) {
  if (sessionId) {
    return (
      <Button variant="ghost" size="sm" className="-mr-2 shrink-0" asChild>
        <Link href={`/sessions/${sessionId}`}>
          Open chat
          <ArrowUpRight />
        </Link>
      </Button>
    );
  }
  const why = refused
    ? "No subagent started, so there is no chat to open."
    : unfinished
      ? "This call was stopped before it finished, so its chat isn't linked here."
      : "Its chat opens once the subagent has started.";
  return (
    <Tooltip>
      <TooltipTrigger asChild>
        {/* A span takes the hover and focus, since a disabled button gets neither. */}
        <span tabIndex={0} className="-mr-2 shrink-0" aria-label={`Open chat: ${why}`}>
          <Button variant="ghost" size="sm" disabled className="pointer-events-none">
            Open chat
            <ArrowUpRight />
          </Button>
        </span>
      </TooltipTrigger>
      <TooltipContent side="top">{why}</TooltipContent>
    </Tooltip>
  );
}
