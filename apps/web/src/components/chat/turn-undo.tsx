"use client";

import { Check, LoaderCircle, Undo2 } from "lucide-react";
import { useState } from "react";

import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogClose,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { Tooltip, TooltipContent, TooltipTrigger } from "@/components/ui/tooltip";
import type { FileChange, TurnSnapshot } from "@/lib/api/client";
import type { ShownMessage } from "@/lib/api/transcript";

// What an undo does to each path, seen from before the turn: a file the turn made goes, the others come back.
const UNDO_LABEL: Record<FileChange["change"], string> = { added: "Removed", modified: "Restored", deleted: "Brought back" };

/** Where each turn's undo control goes: under the turn's last message, by its place in the transcript (ADR-050).
 * Only turns that end among the `shown` messages get one; older ones show once the reader scrolls up to them. */
export function undoPlacement(snapshots: TurnSnapshot[], shown: ShownMessage[]): Map<number, TurnSnapshot> {
  const placed = new Map<number, TurnSnapshot>();
  const first = shown[0]?.seq ?? 0;
  const length = (shown.at(-1)?.seq ?? -1) + 1;
  snapshots.forEach((snapshot, i) => {
    // A turn still going (or whose worker died) has no end yet: it runs to the next turn, or to the end.
    const end = snapshot.end_index ?? snapshots[i + 1]?.start_index ?? length;
    const at = Math.min(end, length) - 1;
    if (at >= first) placed.set(at, snapshot);
  });
  return placed;
}

// "1 file", "3 files".
function plural(count: number, word: string) {
  return `${count} ${word}${count === 1 ? "" : "s"}`;
}

/** "Undo file changes" under a turn that wrote files: a confirm that lists them, or a disabled state saying why. */
export function TurnUndo({
  snapshot,
  running,
  undoing,
  onUndo,
}: {
  snapshot: TurnSnapshot;
  /** A run is going on the session (any run, this undo included). */
  running: boolean;
  /** This snapshot is the one being undone right now. */
  undoing: boolean;
  onUndo: () => void;
}) {
  const [open, setOpen] = useState(false);
  const files = snapshot.undo_files;

  if (snapshot.status === "undone") {
    return (
      <p className="flex items-center gap-1.5 font-mono text-[10.5px] tracking-[0.06em] text-muted-foreground uppercase">
        <Check className="size-3.5" strokeWidth={1.75} aria-hidden />
        File changes undone
      </p>
    );
  }
  // The turn wrote nothing that differs now (or undoing it would change nothing): no control to offer.
  if (snapshot.status === "ready" && files !== null && files.length === 0) return null;

  if (undoing) {
    return (
      <p role="status" className="flex items-center gap-1.5 text-xs text-muted-foreground">
        <LoaderCircle className="size-3.5 animate-spin" strokeWidth={1.75} aria-hidden />
        Putting files back…
      </p>
    );
  }

  const blocked = !snapshot.undoable
    ? `This turn's files weren't saved, so they can't be put back. ${snapshot.reason ?? ""}`.trim()
    : running
      ? "Wait for the agent to finish, then undo. Files can't go back while a run may be changing them."
      : null;
  const count = files ? ` · ${plural(files.length, "file")}` : "";
  const reasonId = `undo-blocked-${snapshot.id}`;

  return (
    <Dialog open={open} onOpenChange={setOpen}>
      <Tooltip>
        {/* A span keeps the tooltip working: a disabled button gets no hover or focus events. */}
        <TooltipTrigger asChild>
          <span className="self-start" tabIndex={blocked ? 0 : undefined} aria-describedby={blocked ? reasonId : undefined}>
            <Button
              variant="ghost"
              size="sm"
              disabled={blocked !== null}
              onClick={() => setOpen(true)}
              className="-ml-2 text-muted-foreground hover:text-foreground"
            >
              <Undo2 strokeWidth={1.75} />
              Undo file changes
              <span className="tabular-nums">{count}</span>
            </Button>
          </span>
        </TooltipTrigger>
        <TooltipContent side="bottom" id={blocked ? reasonId : undefined} className="max-w-72 text-pretty">
          {blocked ?? "Put the files back to how they were before this turn"}
        </TooltipContent>
      </Tooltip>
      <DialogContent className="sm:max-w-lg">
        <DialogHeader>
          <DialogTitle>Undo this turn&apos;s file changes?</DialogTitle>
          <DialogDescription className="text-pretty">
            Files go back to how they were before this turn.
            {snapshot.later_turns > 0 &&
              ` This also undoes the file changes of ${snapshot.later_turns === 1 ? "the turn" : `the ${snapshot.later_turns} turns`} after it.`}{" "}
            The conversation stays as it is, and the agent is told which files went back.
          </DialogDescription>
        </DialogHeader>
        {files ? (
          <ul aria-label="Files that will change" className="max-h-64 overflow-y-auto border">
            {files.map((file) => (
              <li key={file.path} className="flex items-center justify-between gap-3 border-b px-2.5 py-1.5 last:border-b-0">
                <span className="truncate font-mono text-xs" title={file.path}>
                  {file.path}
                </span>
                <span className="shrink-0 font-mono text-[10.5px] tracking-[0.06em] text-muted-foreground uppercase">
                  {UNDO_LABEL[file.change]}
                </span>
              </li>
            ))}
          </ul>
        ) : (
          <p className="border px-2.5 py-2 text-xs text-pretty text-muted-foreground">
            The list of files isn&apos;t known: a turn didn&apos;t finish saving it. Every file it changed still goes back.
          </p>
        )}
        <p className="text-xs text-pretty text-muted-foreground">
          Ignored files, <span className="font-mono">node_modules</span> and files over 10 MB are left as they are. An
          undo can&apos;t be redone.
        </p>
        <DialogFooter>
          <DialogClose asChild>
            <Button variant="outline">Cancel</Button>
          </DialogClose>
          <Button
            variant="destructive"
            onClick={() => {
              setOpen(false);
              onUndo();
            }}
          >
            <Undo2 strokeWidth={1.75} />
            Undo file changes
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}
