"use client";

import { Check, ChevronsUpDown, LoaderCircle, ShieldAlert, ShieldCheck, Undo2 } from "lucide-react";
import { useState } from "react";

import type { SettingsEditor } from "@/components/chat/settings-editor";
import { Button } from "@/components/ui/button";
import { Popover, PopoverContent, PopoverTrigger } from "@/components/ui/popover";
import { Tooltip, TooltipContent, TooltipTrigger } from "@/components/ui/tooltip";
import type { ApprovalMode } from "@/lib/api/client";
import { cn } from "@/lib/utils";

// The two modes (ADR-063), in the words the menu and the trigger use.
const MODES: { mode: ApprovalMode; label: string; hint: string }[] = [
  {
    mode: "ask",
    label: "Ask first",
    hint: "Asks you before it runs a command, fetches a page or uses a connected app. File edits never ask: you can undo them.",
  },
  {
    mode: "full",
    label: "Full access",
    hint: "Higher risk: nothing asks. The agent runs commands and uses your connected apps on its own.",
  },
];

/**
 * How much the agent may do without asking (ADR-039, ADR-063), on the message box: Ask first or Full access,
 * plus the tools this chat always allows, each with "Ask again".
 */
export function ApprovalModePicker({
  editor: update,
  mode,
  allowed,
  running,
}: {
  /** Saves a pick: on the chat, or for the chat its first message makes (ADR-097). */
  editor: SettingsEditor;
  mode: ApprovalMode;
  allowed: string[];
  running: boolean;
}) {
  const [open, setOpen] = useState(false);

  // The API refuses changes mid-run: the run read them when it started.
  const blocked = running ? "Wait for the agent to finish to change what it may do without asking" : null;
  const shown = (update.pending ? update.variables?.approval_mode : undefined) ?? mode;
  const removing = update.pending ? update.variables?.allowed_tools : undefined;
  const full = shown === "full";
  const label = MODES.find((m) => m.mode === shown)?.label ?? shown;

  function select(next: ApprovalMode) {
    if (next === mode) return;
    update.apply({ approval_mode: next });
  }

  function askAgain(tool: string) {
    update.apply({ allowed_tools: allowed.filter((t) => t !== tool) });
  }

  return (
    <Popover open={open} onOpenChange={setOpen}>
      <Tooltip>
        {/* A span keeps the tooltip working: a disabled button gets no hover events. */}
        <TooltipTrigger asChild>
          <span tabIndex={blocked ? 0 : undefined}>
            <PopoverTrigger asChild>
              <Button
                variant="ghost"
                size="sm"
                // Red only for danger (DESIGN.md): full access is the one risky state.
                className={cn(full && "text-destructive hover:text-destructive aria-expanded:text-destructive")}
                disabled={blocked !== null || update.pending}
                aria-label={`Approvals: ${label}${!full && allowed.length ? `, ${allowed.length} always allowed` : ""}`}
                aria-describedby={blocked ? "approval-blocked-reason" : undefined}
              >
                {update.pending ? (
                  <LoaderCircle className="animate-spin" />
                ) : full ? (
                  <ShieldAlert />
                ) : (
                  <ShieldCheck />
                )}
                {label}
                {!full && allowed.length > 0 && (
                  <span className="text-muted-foreground tabular-nums">· {allowed.length} allowed</span>
                )}
                <ChevronsUpDown />
              </Button>
            </PopoverTrigger>
          </span>
        </TooltipTrigger>
        <TooltipContent side="top" id={blocked ? "approval-blocked-reason" : undefined}>
          {blocked ?? "Choose what the agent may do without asking you"}
        </TooltipContent>
      </Tooltip>
      <PopoverContent align="start" side="top" className="w-88 p-0">
        <div role="radiogroup" aria-label="Approvals" className="flex flex-col">
          {MODES.map((m) => {
            const checked = m.mode === mode;
            const danger = m.mode === "full";
            return (
              <button
                key={m.mode}
                type="button"
                role="radio"
                aria-checked={checked}
                disabled={update.pending}
                onClick={() => select(m.mode)}
                className={cn(
                  "flex items-start gap-2 border-b px-3 py-2.5 text-left transition-colors outline-none hover:bg-accent focus-visible:bg-accent disabled:opacity-60",
                  // The selected row: accent fill and the yellow bar on the left (DESIGN.md list cell).
                  checked && "bg-accent shadow-[inset_2px_0_0_var(--primary)]",
                )}
              >
                {danger ? (
                  <ShieldAlert className="mt-0.5 size-4 shrink-0 text-destructive" />
                ) : (
                  <ShieldCheck className="mt-0.5 size-4 shrink-0 text-muted-foreground" />
                )}
                <span className="min-w-0 flex-1">
                  <span className={cn("block text-[12.5px] font-semibold", danger && "text-destructive")}>
                    {m.label}
                  </span>
                  <span className="block text-xs text-pretty text-muted-foreground">{m.hint}</span>
                </span>
                {checked && <Check className="mt-0.5 size-4 shrink-0" aria-hidden />}
              </button>
            );
          })}
        </div>
        <AlwaysAllowed allowed={allowed} full={mode === "full"} removing={removing} busy={update.pending} onAskAgain={askAgain} />
        {update.error !== null && (
          <p role="alert" className="px-3 pb-2 text-xs text-pretty text-destructive">
            Couldn&apos;t change the approvals: {update.error}
          </p>
        )}
      </PopoverContent>
    </Popover>
  );
}

// The tools this chat runs without asking, each with "Ask again"; under full access the list is moot, and says so.
function AlwaysAllowed({
  allowed,
  full,
  removing,
  busy,
  onAskAgain,
}: {
  allowed: string[];
  full: boolean;
  removing: string[] | null | undefined;
  busy: boolean;
  onAskAgain: (tool: string) => void;
}) {
  return (
    <div className="flex flex-col gap-1 px-3 py-2.5">
      <p className="font-mono text-[10.5px] tracking-[0.06em] text-muted-foreground uppercase">
        Always allowed in this chat
      </p>
      {full ? (
        <p className="text-xs text-pretty text-muted-foreground">With full access, every tool runs without asking.</p>
      ) : allowed.length === 0 ? (
        <p className="text-xs text-pretty text-muted-foreground">
          None yet. Pick &ldquo;Always allow&rdquo; when the agent asks, and that tool stops asking in this chat.
        </p>
      ) : (
        <ul className="-mx-3 flex flex-col">
          {allowed.map((tool) => (
            <li key={tool} className="flex items-center gap-2 px-3 py-0.5">
              <span className="min-w-0 flex-1 truncate font-mono text-xs">{tool}</span>
              <Button variant="ghost" size="sm" disabled={busy} onClick={() => onAskAgain(tool)}>
                {removing && !removing.includes(tool) ? <LoaderCircle className="animate-spin" /> : <Undo2 />}
                Ask again
              </Button>
            </li>
          ))}
        </ul>
      )}
    </div>
  );
}
