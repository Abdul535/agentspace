"use client";

import { LoaderCircle } from "lucide-react";

import { ApprovalCard } from "@/components/chat/approval-card";
import { activity } from "@/components/groups/member-turn";
import type { ApprovalDecision, ApprovalRequest, Speaking } from "@/lib/api/client";
import { nameList } from "@/lib/groups";
import { DOCK_ENTER } from "@/lib/motion";
import { cn } from "@/lib/utils";

/**
 * Docked above the message box while a group talks (ADR-110 §7): who speaks, what it is doing and who comes next, and
 * the question it needs answered. It stays for the whole discussion, so nothing jumps between two turns.
 */
export function SpeakingStrip({
  turn,
  inLine,
  approval,
  onAnswer,
}: {
  /** Null for the moment between two turns. */
  turn: Speaking | null;
  /** The discussion waits for a free worker, so nobody speaks yet. */
  inLine: boolean;
  approval: ApprovalRequest | null;
  onAnswer: (toolCallId: string, decision: ApprovalDecision, note?: string) => Promise<void>;
}) {
  const waiting = turn?.status === "awaiting_approval";
  return (
    <section aria-label="Who is speaking" className={cn("mb-3 border bg-card text-sm", DOCK_ENTER)}>
      <div className="flex min-h-9 items-center gap-2 px-3 py-1.5">
        {/* Nothing moves while it waits for the user, so nothing spins. */}
        {waiting ? (
          <span className="size-2 shrink-0 bg-primary" aria-hidden />
        ) : (
          <LoaderCircle className="size-4 shrink-0 animate-spin text-muted-foreground" strokeWidth={1.75} aria-hidden />
        )}
        {turn ? (
          <>
            <span className="min-w-0 truncate">
              <span className="font-medium">{turn.name}</span>
              <span className={waiting ? "text-link" : "text-muted-foreground"}> · {activity(turn)}</span>
            </span>
            <span className="ml-auto min-w-0 truncate text-xs text-muted-foreground">
              {turn.next.length > 0 ? `Next: ${turn.next.join(", ")}` : "Nobody else is waiting to speak"}
            </span>
          </>
        ) : inLine ? (
          // Faded in late: a discussion a worker took at once still looks in line for a moment.
          <span role="status" className="animate-in text-pretty text-muted-foreground fade-in fill-mode-backwards delay-3000">
            Waiting in line… Your message is saved; they start when it&apos;s your turn. Stop cancels it.
          </span>
        ) : (
          // Faded in late: the gap between two turns is a blink, and words that short would only flicker.
          <span className="animate-in text-muted-foreground fade-in fill-mode-backwards delay-500">
            Choosing who speaks next…
          </span>
        )}
      </div>
      {/* Only who speaks is read aloud: every tool call would be too much. */}
      <p role="status" className="sr-only">
        {turn && `${turn.name} is speaking.${turn.next.length > 0 ? ` Next: ${nameList(turn.next)}.` : ""}`}
      </p>
      {approval && (
        <ApprovalCard
          key={approval.tool_call_id}
          request={approval}
          who={turn?.name}
          // Remembered on the member's own chat: the others keep asking.
          alwaysScope={turn ? `for ${turn.name}` : undefined}
          onAnswer={(decision, note) => onAnswer(approval.tool_call_id, decision, note)}
        />
      )}
    </section>
  );
}
