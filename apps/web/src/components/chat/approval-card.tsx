"use client";

import { Check, CheckCheck, LoaderCircle, ShieldAlert, X } from "lucide-react";
import { useEffect, useState } from "react";

import { Button } from "@/components/ui/button";
import { Textarea } from "@/components/ui/textarea";
import type { ApprovalDecision, ApprovalEnd, ApprovalRequest } from "@/lib/api/client";

// The server's limit on a denial note (`NOTE_MAX` in approval.py).
const NOTE_MAX = 2000;

// What the tool call would do, as the user should read it before allowing: bash's command, web_fetch's URL, else its inputs.
function describe(request: ApprovalRequest): { label: string; body: string } {
  const command = request.arguments.command;
  if (request.tool_name === "bash" && typeof command === "string") {
    return { label: "The agent wants to run this command", body: command };
  }
  const url = request.arguments.url;
  if (request.tool_name === "web_fetch" && typeof url === "string") {
    // Anything in the URL reaches that site, so the user reads all of it before allowing.
    return { label: "The agent wants to open this page from our server", body: url };
  }
  return { label: `The agent wants to call ${request.tool_name} with`, body: JSON.stringify(request.arguments, null, 2) };
}

// "9:05" until `expiresAt`, ticking every second; "0:00" once it has passed.
function useTimeLeft(expiresAt: string): string {
  const [now, setNow] = useState(() => Date.now());
  // An effect, not a query: it only ticks a clock for the display.
  useEffect(() => {
    const timer = setInterval(() => setNow(Date.now()), 1000);
    return () => clearInterval(timer);
  }, []);
  const seconds = Math.max(0, Math.round((Date.parse(expiresAt) - now) / 1000));
  return `${Math.floor(seconds / 60)}:${String(seconds % 60).padStart(2, "0")}`;
}

/** The question on a tool call that waits for the user (ADR-039): what it would do, and allow once, always, or deny. */
export function ApprovalCard({
  request,
  onAnswer,
}: {
  request: ApprovalRequest;
  onAnswer: (decision: ApprovalDecision, note?: string) => Promise<void>;
}) {
  const { label, body } = describe(request);
  const timeLeft = useTimeLeft(request.expires_at);
  // Which answer is on its way, so its button spins and the others wait; null when none is.
  const [sending, setSending] = useState<ApprovalDecision | null>(null);
  const [error, setError] = useState<string | null>(null);
  // Deny opens a note field first; the note is optional.
  const [denying, setDenying] = useState(false);
  const [note, setNote] = useState("");

  async function send(decision: ApprovalDecision) {
    setSending(decision);
    setError(null);
    try {
      await onAnswer(decision, decision === "deny" ? note : undefined);
      // Left as "sending" on success: the card closes when the run's stream says the answer landed.
    } catch (e) {
      setSending(null);
      setError(e instanceof Error ? e.message : String(e));
    }
  }

  const busy = sending !== null;
  const spinner = (decision: ApprovalDecision) => sending === decision && <LoaderCircle className="animate-spin" />;

  return (
    <section
      aria-label={`Approve ${request.tool_name}`}
      className="flex flex-col gap-2.5 border-t border-primary/60 bg-primary/5 px-3 py-2.5"
    >
      <p className="flex items-center gap-1.5 text-xs text-pretty">
        <ShieldAlert className="size-3.5 shrink-0 text-link" />
        <span>{label}:</span>
      </p>
      <pre className="max-h-48 overflow-auto border bg-background px-2.5 py-2 font-mono text-xs whitespace-pre-wrap">
        {body}
      </pre>
      {denying ? (
        <form
          className="flex flex-col gap-2"
          onSubmit={(e) => {
            e.preventDefault();
            void send("deny");
          }}
        >
          <Textarea
            autoFocus
            value={note}
            maxLength={NOTE_MAX}
            onChange={(e) => setNote(e.target.value)}
            onKeyDown={(e) => {
              if (e.key === "Escape") setDenying(false);
              if (e.key === "Enter" && !e.shiftKey) {
                e.preventDefault();
                void send("deny");
              }
            }}
            placeholder="Tell the agent why, or what to do instead (optional)"
            aria-label="Why you're denying it (optional)"
            className="min-h-16 text-sm"
            disabled={busy}
          />
          <div className="flex flex-wrap items-center gap-2">
            <Button type="submit" size="sm" variant="outline" className="text-destructive" disabled={busy}>
              {spinner("deny") || <X />}
              Deny
            </Button>
            <Button type="button" size="sm" variant="ghost" disabled={busy} onClick={() => setDenying(false)}>
              Back
            </Button>
          </div>
        </form>
      ) : (
        <div className="flex flex-wrap items-center gap-2">
          {/* Focused when the card appears, so Enter allows once and Tab reaches the rest. */}
          <Button size="sm" autoFocus disabled={busy} onClick={() => void send("once")}>
            {spinner("once") || <Check />}
            Allow once
          </Button>
          <Button size="sm" variant="outline" disabled={busy} onClick={() => void send("always")}>
            {spinner("always") || <CheckCheck />}
            Always allow {request.tool_name} here
          </Button>
          <Button size="sm" variant="outline" className="text-destructive" disabled={busy} onClick={() => setDenying(true)}>
            <X />
            Deny…
          </Button>
          <span className="ml-auto font-mono text-[10.5px] tracking-[0.06em] text-muted-foreground uppercase tabular-nums">
            Denied if no answer in {timeLeft}
          </span>
        </div>
      )}
      {error && (
        <p role="alert" className="text-xs text-destructive">
          Couldn&apos;t send your answer: {error}
        </p>
      )}
    </section>
  );
}

/** How a question was settled: from the live stream, or saved on a skipped call's result (`details.approval`). */
export type Settled = Pick<ApprovalEnd, "outcome" | "note">;

// The outcome a skipped call's saved result carries, if the user (or the time limit) skipped it.
export function settledFrom(details: Record<string, unknown> | null | undefined): Settled | null {
  const approval = details?.approval as Settled | undefined;
  return approval && typeof approval.outcome === "string" ? approval : null;
}

/** One line on a tool call once its question is settled: who decided what. */
export function ApprovalOutcome({ outcome }: { outcome: Settled }) {
  const text = {
    once: "Allowed once by you",
    always: "Allowed by you, always in this session",
    deny: outcome.note ? `Denied by you: “${outcome.note}”` : "Denied by you",
    timeout: "Denied: no answer in time",
  }[outcome.outcome];
  const denied = outcome.outcome === "deny" || outcome.outcome === "timeout";
  return (
    <p className={`border-t px-3 py-1.5 text-xs text-pretty ${denied ? "text-destructive" : "text-muted-foreground"}`}>
      {text}
    </p>
  );
}
