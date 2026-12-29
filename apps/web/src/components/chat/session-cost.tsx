import { CircleDollarSign } from "lucide-react";

import { Tooltip, TooltipContent, TooltipTrigger } from "@/components/ui/tooltip";
import type { Message, SessionUsage } from "@/lib/api/client";

// Adds up what the model replies among `messages` cost (pi's `usage-totals.ts`), as the server does for the whole chat.
// Failed tries that were retried (ADR-049) count too: the provider may have billed them.
// A subagent's replies live in its own chat; its call's result carries their sum, which counts here too (ADR-052).
// Cache figures (ADR-053) are this chat's own replies; replies saved before step 36 have none, which count as zero.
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
    // A group's replies live in its members' chats; each turn carries what it cost, silent ones too (ADR-110).
    if (message.role === "member_turn") {
      total += message.cost.total;
      if (message.outcome === "said") replies += 1;
      if (message.cost.estimated) estimated = true;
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

/** Nothing summed yet: stands in for the usage an API older than ADR-077 doesn't send, so every reply is added here. */
export const NO_USAGE: SessionUsage = {
  through: 0,
  total: 0,
  replies: 0,
  retried: 0,
  subagents: 0,
  estimated: false,
  cache_read: 0,
  cache_write: 0,
  cache_saved: 0,
  inherited: 0,
};

// Dollars with enough digits that a cheap session doesn't read as $0.00.
export function dollars(amount: number): string {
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
// The server sums the chat's replies through `usage.through` messages (ADR-077), so a long chat's cost needs none of
// them loaded; the replies `after` that, from a run going or just ended, are added here. A branch (ADR-054) counts only
// its own replies: the copied ones were paid for in the original chat, and the server counts them apart.
export function SessionCost({ usage, after }: { usage: SessionUsage; after: Message[] }) {
  const live = sessionCost(after);
  const total = usage.total + live.total;
  const replies = usage.replies + live.replies;
  const retried = usage.retried + live.retried;
  const subagents = usage.subagents + live.subagents;
  const estimated = usage.estimated || live.estimated;
  if (replies + retried === 0) return null;
  const inherited = usage.inherited;
  const note = inherited
    ? `. Not counting the ${inherited} copied ${inherited === 1 ? "reply" : "replies"}, paid for in the original chat`
    : "";
  const source = estimated ? "some replies estimated from list prices" : "as billed by OpenRouter";
  const tries = retried ? ` and ${retried} failed ${retried === 1 ? "try that was" : "tries that were"} retried` : "";
  const helpers = subagents ? ` and ${subagents} ${subagents === 1 ? "subagent" : "subagents"}` : "";
  const cache = cacheLine(
    usage.cache_read + live.cacheRead,
    usage.cache_write + live.cacheWrite,
    usage.cache_saved + live.cacheSaved,
  );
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
