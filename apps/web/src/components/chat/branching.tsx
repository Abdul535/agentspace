"use client";

import { ArrowLeft, GitBranch, LoaderCircle, Pencil, SendHorizontal } from "lucide-react";
import Link from "next/link";
import { useState } from "react";

import { Button } from "@/components/ui/button";
import { Textarea } from "@/components/ui/textarea";
import { Tooltip, TooltipContent, TooltipTrigger } from "@/components/ui/tooltip";
import type { BranchPublic } from "@/lib/api/client";

/** Why the branch actions are off right now, or null when they can be used. */
export function branchBlocked(running: boolean, pending: boolean): string | null {
  if (running) return "Wait for the agent to finish, then branch. A branch starts from saved messages only.";
  if (pending) return "Making a branch…";
  return null;
}

// One small action under a message; a disabled one keeps a tooltip saying why (a span, since disabled buttons get no events).
function Action({
  label,
  hint,
  blocked,
  busy,
  icon,
  iconOnly = false,
  onClick,
}: {
  label: string;
  hint: string;
  blocked: string | null;
  busy?: boolean;
  icon: React.ReactNode;
  iconOnly?: boolean;
  onClick: () => void;
}) {
  return (
    <Tooltip>
      <TooltipTrigger asChild>
        <span tabIndex={blocked ? 0 : undefined} className="inline-flex">
          <Button
            variant="ghost"
            size="sm"
            disabled={blocked !== null}
            onClick={onClick}
            aria-label={iconOnly ? label : undefined}
            className={`${iconOnly ? "h-9" : "h-7"} px-2 text-xs text-muted-foreground hover:text-foreground`}
          >
            {busy ? <LoaderCircle className="animate-spin" strokeWidth={1.5} /> : icon}
            {!iconOnly && (busy ? "Branching…" : label)}
          </Button>
        </span>
      </TooltipTrigger>
      <TooltipContent side="bottom" className="max-w-72 text-pretty">
        {blocked ?? hint}
      </TooltipContent>
    </Tooltip>
  );
}

/** "Branch from here" (and "Edit and resend" on a prompt) under a message; faint until the message is hovered or focused. */
export function MessageActions({
  align,
  blocked,
  busy,
  error,
  compact = false,
  onBranch,
  onEdit,
}: {
  align: "start" | "end";
  blocked: string | null;
  /** This message's branch is being made right now. */
  busy: boolean;
  /** Why making a branch from this message failed, shown until the next try. */
  error: string | null;
  /** Only the branch icon, beside a tool call in an opened group (ADR-105) instead of under it. */
  compact?: boolean;
  onBranch: () => void;
  /** Present on the user's own prompts only. */
  onEdit?: () => void;
}) {
  const stacked = `flex flex-col gap-1 ${align === "end" ? "items-end self-end" : "items-start self-start"}`;
  return (
    // Compact, both parts lay out in the wrapping row they sit in: the icon at its end, an error on a line of its own.
    <div className={compact ? "contents" : stacked}>
      <div
        className={`${compact ? "shrink-0" : "-mx-2"} flex gap-0.5 transition-opacity duration-150 group-hover/message:opacity-100 focus-within:opacity-100 ${
          busy || error ? "opacity-100" : "opacity-0 max-sm:opacity-100"
        }`}
      >
        {onEdit && (
          <Action
            label="Edit and resend"
            hint="Change this message and send it in a new branch; this chat stays as it is"
            blocked={blocked}
            icon={<Pencil strokeWidth={1.5} />}
            onClick={onEdit}
          />
        )}
        <Action
          label="Branch from here"
          hint="Start a new chat with the messages up to here and the files as they were then"
          blocked={busy ? null : blocked}
          busy={busy}
          icon={<GitBranch strokeWidth={1.5} />}
          iconOnly={compact}
          onClick={onBranch}
        />
      </div>
      {error && (
        <p role="alert" className={`text-xs text-pretty text-destructive ${compact ? "basis-full px-3 pb-1.5" : ""}`}>
          Couldn&apos;t branch: {error}
        </p>
      )}
    </div>
  );
}

/** A prompt being edited for "edit and resend": the text, and sending it to a new branch or cancelling. */
export function EditAndResend({
  initial,
  hasImages,
  busy,
  blocked,
  error,
  onSend,
  onCancel,
}: {
  initial: string;
  hasImages: boolean;
  busy: boolean;
  blocked: string | null;
  error: string | null;
  onSend: (text: string) => void;
  onCancel: () => void;
}) {
  const [text, setText] = useState(initial);
  const empty = !text.trim() && !hasImages;
  const reason = busy ? null : (blocked ?? (empty ? "Type a message, or cancel." : null));
  return (
    <div className="flex w-full max-w-[85%] flex-col gap-2 self-end">
      <Textarea
        autoFocus
        aria-label="Edited message"
        value={text}
        onChange={(e) => setText(e.target.value)}
        onKeyDown={(e) => {
          if (e.key === "Escape") onCancel();
          if (e.key === "Enter" && !e.shiftKey && !reason && !busy) {
            e.preventDefault();
            onSend(text);
          }
        }}
        className="min-h-20"
      />
      <p className="text-xs text-pretty text-muted-foreground">
        Sends in a new branch with the messages before this one
        {hasImages ? " and this message's images" : ""}. This chat stays as it is.
      </p>
      {error && (
        <p role="alert" className="text-xs text-pretty text-destructive">
          Couldn&apos;t branch: {error}
        </p>
      )}
      <div className="flex justify-end gap-2">
        <Button variant="outline" size="sm" onClick={onCancel} disabled={busy}>
          Cancel
        </Button>
        <Tooltip>
          <TooltipTrigger asChild>
            <span tabIndex={reason ? 0 : undefined} className="inline-flex">
              <Button size="sm" disabled={reason !== null || busy} onClick={() => onSend(text)}>
                {busy ? <LoaderCircle className="animate-spin" /> : <SendHorizontal />}
                {busy ? "Branching…" : "Send in a new branch"}
              </Button>
            </span>
          </TooltipTrigger>
          {reason && (
            <TooltipContent side="bottom" className="max-w-72 text-pretty">
              {reason}
            </TooltipContent>
          )}
        </Tooltip>
      </div>
    </div>
  );
}

/** Where a branch's own messages start: everything above was copied from the source chat. */
export function BranchDivider({ sourceId, sourceTitle }: { sourceId: string | null; sourceTitle: string | null }) {
  return (
    <div role="note" className="flex items-center gap-3 text-xs text-muted-foreground">
      <div className="h-px flex-1 bg-border" />
      <span className="flex items-center gap-1.5 text-balance">
        <GitBranch className="size-3.5 shrink-0" strokeWidth={1.5} aria-hidden />
        Branched here · messages above came from{" "}
        {sourceId ? (
          <Link href={`/sessions/${sourceId}`} className="text-link underline-offset-2 hover:underline">
            {sourceTitle ?? "the original chat"}
          </Link>
        ) : (
          "a chat that was deleted"
        )}
      </span>
      <div className="h-px flex-1 bg-border" />
    </div>
  );
}

/** On the source chat, under the message a branch came from: a link to each branch. */
export function BranchLinks({ branches }: { branches: BranchPublic[] }) {
  return (
    <div className="flex flex-wrap items-center gap-x-3 gap-y-1 self-start text-xs text-muted-foreground">
      <GitBranch className="size-3.5 shrink-0" strokeWidth={1.5} aria-hidden />
      <span>{branches.length === 1 ? "1 branch:" : `${branches.length} branches:`}</span>
      {branches.map((branch) => (
        <Link
          key={branch.id}
          href={`/sessions/${branch.id}`}
          className="max-w-64 truncate text-link underline-offset-2 hover:underline"
        >
          {branch.title ?? "Untitled chat"}
        </Link>
      ))}
    </div>
  );
}

/** Under the header of a branch: where it came from, and the way back. */
export function BranchOrigin({
  sourceId,
  sourceTitle,
  at,
}: {
  sourceId: string | null;
  sourceTitle: string | null;
  at: number;
}) {
  const where = at === 0 ? "before its first message" : `after ${at} ${at === 1 ? "message" : "messages"}`;
  return (
    <div className="flex h-9 shrink-0 items-center gap-2 border-b px-6 text-xs text-muted-foreground">
      <GitBranch className="size-3.5 shrink-0" strokeWidth={1.5} aria-hidden />
      {sourceId ? (
        <>
          <span className="truncate">
            Branch of <span className="text-foreground">{sourceTitle ?? "another chat"}</span> · {where}
          </span>
          <Button variant="ghost" size="sm" className="ml-auto h-7 shrink-0 px-2 text-xs" asChild>
            <Link href={`/sessions/${sourceId}`}>
              <ArrowLeft strokeWidth={1.5} />
              Back to the original
            </Link>
          </Button>
        </>
      ) : (
        <span className="truncate">Branch of a chat that was deleted; its messages up to here were copied.</span>
      )}
    </div>
  );
}
