import { CircleDollarSign } from "lucide-react";

import { Tooltip, TooltipContent, TooltipTrigger } from "@/components/ui/tooltip";
import type { Message } from "@/lib/api/client";

// Adds up what every model reply in the transcript cost (pi's `usage-totals.ts`); compaction keeps old replies, so this is the whole session.
// Failed tries that were retried (ADR-049) count too: the provider may have billed them.
// A subagent's replies live in its own chat; its call's result carries their sum, which counts here too (ADR-052).
// Cache figures (ADR-053) are this chat's own replies; the API loads replies saved before step 36 with zeros.
export function sessionCost(messages: Message[]): {
  total: number;
  replies: number;
  retried: number;
  subagents: number;
  estimated: boolean;
  cacheRead: number;
  cacheWrite: number;
  cacheSaved: number;
} {
  let cacheRead = 0;
  let cacheWrite = 0;
  let cacheSaved = 0;
  let total = 0;
  let replies = 0;
  let retried = 0;
  let subagents = 0;
  let estimated = false;
  for (const message of messages) {
    if (message.role === "tool_result" && message.tool_name === "subagent") {
      const cost = message.details?.cost as { total?: unknown; estimated?: unknown } | undefined;
      if (typeof cost?.total !== "number") continue;
      total += cost.total;
      subagents += 1;
      if (cost.estimated !== false) estimated = true;
      continue;
    }
    if (message.role !== "assistant") continue;
    const cost = message.usage.cost;
    total += cost.total;
    cacheRead += message.usage.cache_read;
    cacheWrite += message.usage.cache_write;
    cacheSaved += cost.cache_saved;
    if (message.retried) retried += 1;
    else replies += 1;
    // Not billed: a list-price estimate, or $0 when the catalog had no price (or the reply predates step 34).
    if (!cost.from_provider) estimated = true;
  }
  return { total, replies, retried, subagents, estimated, cacheRead, cacheWrite, cacheSaved };
}

// Dollars with enough digits that a cheap session doesn't read as $0.00.
function dollars(amount: number): string {
  const digits = amount === 0 ? 2 : amount < 0.01 ? 4 : amount < 1 ? 3 : 2;
  return `$${amount.toFixed(digits)}`;
}

// What the prompt cache did, in one line; null when the model never read or wrote it.
function cacheLine(read: number, write: number, saved: number): string | null {
  if (read === 0 && write === 0) return null;
  const tokens = (n: number) => n.toLocaleString("en-US");
  // Claude bills a cache write a little above the input price; it pays off from the next reply on.
  if (saved <= 0) return `Prompt cache: ${tokens(write)} tokens stored for the next reply.`;
  return `Prompt cache: ${tokens(read)} tokens reused, saving ≈${dollars(saved)}.`;
}

/** The session's running cost in the chat header; hidden until the model has replied once. */
// A branch (ADR-054) counts only its own replies: the `copied` ones before them were paid for in the original chat.
export function SessionCost({ messages, copied = 0 }: { messages: Message[]; copied?: number }) {
  const { total, replies, retried, subagents, estimated, cacheRead, cacheWrite, cacheSaved } = sessionCost(
    messages.slice(copied),
  );
  if (replies + retried === 0) return null;
  const inherited = copied ? sessionCost(messages.slice(0, copied)).replies : 0;
  const note = inherited
    ? `. Not counting the ${inherited} copied ${inherited === 1 ? "reply" : "replies"}, paid for in the original chat`
    : "";
  const source = estimated ? "some replies estimated from list prices" : "as billed by OpenRouter";
  const tries = retried ? ` and ${retried} failed ${retried === 1 ? "try that was" : "tries that were"} retried` : "";
  const helpers = subagents ? ` and ${subagents} ${subagents === 1 ? "subagent" : "subagents"}` : "";
  const cache = cacheLine(cacheRead, cacheWrite, cacheSaved);
  return (
    <Tooltip>
      <TooltipTrigger asChild>
        {/* Focusable, so keyboard users reach the breakdown too. */}
        <span
          tabIndex={0}
          className="flex shrink-0 items-center gap-1 rounded-sm text-xs text-muted-foreground tabular-nums outline-none focus-visible:ring-2 focus-visible:ring-ring"
          aria-label={`This chat's cost: ${estimated ? "about " : ""}${dollars(total)}`}
        >
          <CircleDollarSign className="size-3.5" aria-hidden />
          {estimated && "≈"}
          {dollars(total)}
        </span>
      </TooltipTrigger>
      <TooltipContent side="bottom" className="max-w-72 flex-col items-start gap-0.5 text-pretty tabular-nums">
        <span>
          {replies} {replies === 1 ? "reply" : "replies"}
          {tries}
          {helpers}, {source}
          {note}.
        </span>
        {cache && <span>{cache}</span>}
      </TooltipContent>
    </Tooltip>
  );
}
