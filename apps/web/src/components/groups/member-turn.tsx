"use client";

import { code } from "@streamdown/code";
import { ArrowUpRight, Bot, CircleSlash, Moon, TriangleAlert } from "lucide-react";
import Link from "next/link";
import type { ReactNode } from "react";
import { Streamdown } from "streamdown";

import { dollars } from "@/components/chat/session-cost";
import { Button } from "@/components/ui/button";
import type { MemberTurnMessage, Speaking } from "@/lib/api/client";
import { useSpeakerDraft } from "@/lib/api/use-speaker-draft";
import { mayBePass, nameList } from "@/lib/groups";
import { cn } from "@/lib/utils";

// Shiki highlighting for fenced code; defined once so Streamdown's memo isn't broken by a new object each render.
const plugins = { code };

// The box of one member's turn, finished or still being written, so the reply takes the live one's place unmoved.
function TurnCard({
  name,
  handle,
  sessionId,
  link,
  note,
  children,
}: {
  name: string;
  handle: string;
  sessionId: string;
  /** What the link to the member's own chat says. */
  link: string;
  /** The tools it used and what it cost, beside the link. */
  note?: ReactNode;
  children: ReactNode;
}) {
  return (
    <article aria-label={name} className="@container border bg-card">
      <header className="flex min-h-9 items-center gap-2 border-b bg-muted px-3 py-1">
        <Bot className="size-4 shrink-0 text-muted-foreground" strokeWidth={1.75} aria-hidden />
        <span className="max-w-[40%] shrink-0 truncate text-sm font-medium">{name}</span>
        <span className="hidden shrink-0 font-mono text-xs text-muted-foreground @sm:inline">@{handle}</span>
        <span className="ml-auto min-w-0 truncate text-xs text-muted-foreground tabular-nums">{note}</span>
        <Button variant="ghost" size="sm" className="-mr-2 shrink-0 text-muted-foreground" asChild>
          <Link href={`/sessions/${sessionId}`} title={link}>
            {/* A narrow card (a side panel is open) keeps only the arrow; the words are still read aloud. */}
            <span className="sr-only @sm:not-sr-only">{link}</span>
            <ArrowUpRight />
          </Link>
        </Button>
      </header>
      <div className="px-3 py-2.5">{children}</div>
    </article>
  );
}

/** One member's finished turn in the group (ADR-110 §7): its reply, or why there is none. */
export function MemberTurn({ turn }: { turn: MemberTurnMessage }) {
  const cost = turn.cost.total > 0 ? `${turn.cost.estimated ? "≈" : ""}${dollars(turn.cost.total)}` : null;
  const note = [turn.tools.length > 0 ? `Used ${turn.tools.join(", ")}` : null, cost].filter(Boolean).join(" · ");
  return (
    <TurnCard
      name={turn.name}
      handle={turn.handle}
      sessionId={turn.session_id}
      link={`See what ${turn.name} did`}
      note={note}
    >
      {turn.outcome === "said" ? (
        <Streamdown plugins={plugins} mode="static">
          {turn.text}
        </Streamdown>
      ) : (
        <NoReply turn={turn} />
      )}
    </TurnCard>
  );
}

// Why a turn has no reply. Only a failure is red: Stop is something the user did (DESIGN.md).
function NoReply({ turn }: { turn: MemberTurnMessage }) {
  const failed = turn.outcome === "failed";
  const Icon = failed ? TriangleAlert : CircleSlash;
  const why = failed
    ? `${turn.name} couldn't answer. ${turn.reason ?? ""}`
    : turn.outcome === "interrupted"
      ? `${turn.name} was cut off: the server running it stopped. What it had done so far is kept.`
      : `Stopped before ${turn.name} finished. What it had done so far is kept.`;
  return (
    <p className={cn("flex items-start gap-2 text-sm text-pretty", failed ? "text-destructive" : "text-muted-foreground")}>
      <Icon className="mt-0.5 size-4 shrink-0" strokeWidth={1.75} aria-hidden />
      {why.trim()}
    </p>
  );
}

/** Members who had nothing to add, in one quiet line, so silence never looks like something went missing. */
export function Passes({ turns }: { turns: MemberTurnMessage[] }) {
  const names = [...new Set(turns.map((turn) => turn.name))];
  return (
    <p className="flex items-center gap-1.5 text-xs text-pretty text-muted-foreground">
      <Moon className="size-3.5 shrink-0" strokeWidth={1.75} aria-hidden />
      {nameList(names)} had nothing to add
    </p>
  );
}

/** The turn going on now: the reply as it is written, or what the member is doing until it writes. */
export function LiveTurn({ turn }: { turn: Speaking }) {
  const draft = useSpeakerDraft(turn.session_id);
  // A reply that may still be "(pass)" isn't shown: it would flash up and then turn into "had nothing to add".
  const words = draft.text !== null && !mayBePass(draft.text) ? draft.text : null;
  return (
    <TurnCard name={turn.name} handle={turn.handle} sessionId={turn.session_id} link={`Watch ${turn.name} work`}>
      {words !== null ? (
        <Streamdown plugins={plugins} isAnimating>
          {words}
        </Streamdown>
      ) : (
        <p className="flex items-center gap-2 text-sm text-muted-foreground">
          <span className="size-1.5 animate-pulse rounded-full bg-primary motion-reduce:animate-none" aria-hidden />
          {draft.starting ? "Starting the group's computer… usually a few seconds." : `${activity(turn)}…`}
        </p>
      )}
    </TurnCard>
  );
}

/** What the speaking member is doing, as it reads after its name or on its own. */
export function activity(turn: Speaking): string {
  if (turn.status === "awaiting_approval") return "Waiting for your answer";
  return turn.tool ? `Running ${turn.tool}` : "Thinking";
}
