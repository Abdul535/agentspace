"use client";

import { ArrowLeft, ChevronRight, FileX, GitCompareArrows, LoaderCircle } from "lucide-react";

import { AwayState, ErrorRetry, FileIcon } from "@/components/files/workspace-states";
import { Button } from "@/components/ui/button";
import { Skeleton } from "@/components/ui/skeleton";
import type { FileChange, TurnSnapshot } from "@/lib/api/client";
import { textOf } from "@/lib/api/content";
import { FileGoneError, useTurnDiff } from "@/lib/api/files";
import type { ShownMessage } from "@/lib/api/transcript";
import { cn } from "@/lib/utils";

/** One file of one turn, picked in the Changes list. */
export type PickedChange = { snapshotId: string; path: string; change: FileChange["change"] };

// Words people read, not git's A/M/D, each with its own dot colour (CompanyOS does the same).
export const CHANGE_LABEL: Record<FileChange["change"], { word: string; dot: string }> = {
  added: { word: "Added", dot: "bg-success" },
  modified: { word: "Edited", dot: "bg-primary" },
  deleted: { word: "Removed", dot: "bg-destructive" },
};

// The request a turn answered, so a group says which one it was.
// start_index is the first message the run added, so the prompt sits just before it; a Resume run
// adds none, so walk back to the nearest prompt (the request it carried on with). Null when it's in the part of the
// chat not loaded yet (ADR-077).
function promptOf(messages: ShownMessage[], snapshot: TurnSnapshot): string | null {
  for (let i = messages.findLastIndex((m) => m.seq <= snapshot.start_index); i >= 0; i--) {
    const message = messages[i].message;
    if (message.role === "user") return textOf(message.content);
    if (message.role === "playbook_step") return `${message.playbook}: ${message.title}`;
  }
  return (messages[0]?.seq ?? 0) > 0 ? null : "";
}

/** How many file changes the chat's turns hold, for the tab's count. */
export function changeCount(snapshots: TurnSnapshot[]): number {
  return snapshots.reduce((total, s) => total + (s.files?.length ?? 0), 0);
}

/** Every turn that wrote files, newest first, each with its files; a file opens its diff. */
export function ChangesList({
  snapshots,
  messages,
  loading,
  onPick,
}: {
  snapshots: TurnSnapshot[];
  messages: ShownMessage[];
  loading: boolean;
  onPick: (picked: PickedChange) => void;
}) {
  if (loading) {
    return (
      <div className="flex flex-col gap-2 p-3" aria-busy="true" aria-label="Loading changes">
        <Skeleton className="h-4 w-1/2" />
        <Skeleton className="h-6 w-full" />
        <Skeleton className="h-6 w-full" />
      </div>
    );
  }
  if (snapshots.length === 0) {
    return (
      <div className="flex flex-col items-center gap-2 px-6 py-12 text-center">
        <GitCompareArrows className="size-6 text-muted-foreground" strokeWidth={1.75} aria-hidden />
        <p className="font-medium">No changes yet</p>
        <p className="text-xs text-pretty text-muted-foreground">
          Each turn that creates, edits or deletes files is listed here, with what it changed.
        </p>
      </div>
    );
  }
  const numbered = snapshots.map((snapshot, i) => ({ snapshot, number: i + 1 })).reverse();
  return (
    <ol className="flex flex-col">
      {numbered.map(({ snapshot, number }) => (
        <TurnGroup key={snapshot.id} snapshot={snapshot} number={number} prompt={promptOf(messages, snapshot)} onPick={onPick} />
      ))}
    </ol>
  );
}

function TurnGroup({
  snapshot,
  number,
  prompt,
  onPick,
}: {
  snapshot: TurnSnapshot;
  number: number;
  /** Null when the prompt is in the part of the chat not loaded yet. */
  prompt: string | null;
  onPick: (picked: PickedChange) => void;
}) {
  const undone = snapshot.status === "undone";
  return (
    <li className="border-b">
      <div className="flex items-center gap-2 bg-muted px-3 py-1.5">
        <span className="shrink-0 font-mono text-[10.5px] tracking-[0.06em] text-muted-foreground uppercase tabular-nums">
          Turn {number}
        </span>
        <span className={cn("min-w-0 flex-1 truncate text-xs", prompt === null && "text-muted-foreground")} title={prompt ?? undefined}>
          {prompt === null ? "Earlier in this chat" : prompt || "—"}
        </span>
        {undone && (
          <span className="shrink-0 border border-input px-1.5 py-0.5 font-mono text-[10.5px] tracking-[0.06em] text-muted-foreground uppercase">
            Undone
          </span>
        )}
      </div>
      {snapshot.status === "unavailable" ? (
        <p className="px-3 py-2 text-xs text-pretty text-muted-foreground">
          This turn changed files, but they couldn&apos;t be recorded: {snapshot.reason ?? "no snapshot."}
        </p>
      ) : snapshot.files === null ? (
        <p role="status" className="flex items-center gap-2 px-3 py-2 text-xs text-muted-foreground">
          <LoaderCircle className="size-3.5 shrink-0 animate-spin" aria-hidden />
          Working… this turn&apos;s changes show when it ends. All files updates as it goes.
        </p>
      ) : snapshot.files.length === 0 ? (
        <p className="px-3 py-2 text-xs text-muted-foreground">This turn ran tools but left every file as it was.</p>
      ) : (
        <ul className={cn(undone && "opacity-60")}>
          {snapshot.files.map((file) => (
            <li key={file.path}>
              <button
                type="button"
                className="flex w-full items-center gap-2 px-3 py-1.5 text-left transition-colors duration-150 hover:bg-accent focus-visible:bg-accent focus-visible:outline-none"
                onClick={() => onPick({ snapshotId: snapshot.id, path: file.path, change: file.change })}
              >
                <FileIcon name={file.path} className="size-4 shrink-0 text-muted-foreground" />
                <span className="min-w-0 flex-1 truncate font-mono text-xs" title={file.path}>
                  {file.path}
                </span>
                <ChangeMark change={file.change} />
                <ChevronRight className="size-3.5 shrink-0 text-muted-foreground" aria-hidden />
              </button>
            </li>
          ))}
        </ul>
      )}
    </li>
  );
}

/** "Added" / "Edited" / "Removed" with its coloured dot; the word carries it, the colour only helps. */
export function ChangeMark({ change }: { change: FileChange["change"] }) {
  const { word, dot } = CHANGE_LABEL[change];
  return (
    <span className="flex shrink-0 items-center gap-1.5 font-mono text-[10.5px] tracking-[0.06em] text-muted-foreground uppercase">
      <span className={cn("size-1.5 rounded-full", dot)} aria-hidden />
      {word}
    </span>
  );
}

// One line of a unified diff, typed by its first character; headers before the first hunk are dropped.
type DiffLine = { kind: "add" | "del" | "ctx" | "hunk" | "note"; text: string };

function parsePatch(patch: string): DiffLine[] {
  const lines: DiffLine[] = [];
  let inHunk = false;
  for (const line of patch.split("\n")) {
    if (line.startsWith("@@")) {
      inHunk = true;
      lines.push({ kind: "hunk", text: line });
    } else if (!inHunk) {
      continue;
    } else if (line.startsWith("+")) {
      lines.push({ kind: "add", text: line.slice(1) });
    } else if (line.startsWith("-")) {
      lines.push({ kind: "del", text: line.slice(1) });
    } else if (line.startsWith("\\")) {
      lines.push({ kind: "note", text: line.slice(2) });
    } else if (line.length > 0) {
      lines.push({ kind: "ctx", text: line.slice(1) });
    }
  }
  return lines;
}

/** One turn's change to one file, as a diff from before the turn to after it. */
export function DiffView({ sessionId, picked, onBack }: { sessionId: string; picked: PickedChange; onBack: () => void }) {
  const query = useTurnDiff(sessionId, picked.snapshotId, picked.path);
  const diff = query.data?.status === "ready" ? query.data : null;
  const lines = diff?.patch ? parsePatch(diff.patch) : [];
  const added = lines.filter((l) => l.kind === "add").length;
  const removed = lines.filter((l) => l.kind === "del").length;

  return (
    <div className="flex min-h-0 flex-1 flex-col">
      <div className="flex h-10 shrink-0 items-center gap-2 border-b px-2">
        <Button variant="ghost" size="icon-sm" aria-label="Back to changes" onClick={onBack}>
          <ArrowLeft />
        </Button>
        <span className="min-w-0 flex-1 truncate font-mono text-xs" title={picked.path}>
          {picked.path}
        </span>
        {diff?.patch && (
          <span className="shrink-0 font-mono text-[10.5px] tabular-nums">
            <span className="text-success">+{added}</span> <span className="text-destructive">−{removed}</span>
          </span>
        )}
        <ChangeMark change={picked.change} />
      </div>
      <div className="min-h-0 flex-1 overflow-auto">
        {query.isPending ? (
          <div className="flex flex-col gap-2 p-3" aria-busy="true" aria-label="Loading the diff">
            <Skeleton className="h-4 w-3/4" />
            <Skeleton className="h-4 w-1/2" />
          </div>
        ) : query.error instanceof FileGoneError ? (
          <p className="flex items-center gap-2 px-3 py-6 text-xs text-pretty text-muted-foreground">
            <FileX className="size-4 shrink-0" strokeWidth={1.75} aria-hidden />
            {query.error.message}
          </p>
        ) : query.isError ? (
          <ErrorRetry
            className="py-4"
            message={`Couldn't load the diff: ${query.error.message}`}
            retrying={query.isFetching}
            onRetry={() => query.refetch()}
          />
        ) : query.data.status !== "ready" ? (
          <AwayState sessionId={sessionId} away={query.data} />
        ) : query.data.binary ? (
          <p className="px-3 py-6 text-xs text-pretty text-muted-foreground">
            A binary file: there are no lines to compare. Open it from All files to see it now.
          </p>
        ) : query.data.too_big ? (
          <p className="px-3 py-6 text-xs text-pretty text-muted-foreground">
            This change is too big to show here. Open the file from All files to see it now.
          </p>
        ) : lines.length === 0 ? (
          <p className="px-3 py-6 text-xs text-muted-foreground">
            {picked.change === "added" || picked.change === "deleted" ? "An empty file." : "Only the file's permissions changed."}
          </p>
        ) : (
          <pre className="py-1 font-mono text-xs leading-5">
            {lines.map((line, i) => (
              <div
                key={i}
                className={cn(
                  "flex px-3",
                  line.kind === "add" && "bg-success-surface",
                  line.kind === "del" && "bg-destructive/10",
                  (line.kind === "hunk" || line.kind === "note") && "bg-muted text-muted-foreground",
                )}
              >
                <span
                  className={cn(
                    "w-4 shrink-0 select-none",
                    line.kind === "add" ? "text-success" : line.kind === "del" ? "text-destructive" : "text-muted-foreground",
                  )}
                  aria-hidden
                >
                  {line.kind === "add" ? "+" : line.kind === "del" ? "−" : ""}
                </span>
                {/* The sign is hidden from screen readers; these words say what the colour shows. */}
                {line.kind === "add" && <span className="sr-only">Added: </span>}
                {line.kind === "del" && <span className="sr-only">Removed: </span>}
                <span className="whitespace-pre">{line.text || " "}</span>
              </div>
            ))}
          </pre>
        )}
      </div>
    </div>
  );
}
