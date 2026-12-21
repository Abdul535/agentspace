"use client";

import { BookOpen, CircleAlert, FileText, Loader2, Plus, RotateCw } from "lucide-react";
import Link from "next/link";
import { useEffect, useRef } from "react";

import { Button } from "@/components/ui/button";
import type { CommandInfo } from "@/lib/api/client";
import { cn } from "@/lib/utils";

export const COMMAND_MENU_ID = "command-menu";

/** The id of one option, for the textarea's `aria-activedescendant`. */
export function commandOptionId(index: number): string {
  return `${COMMAND_MENU_ID}-option-${index}`;
}

/**
 * The composer's `/` menu (ADR-044): the matching templates and skills above the input. Focus stays in the
 * textarea, which drives it with the keyboard; this only shows the list and takes mouse picks.
 */
export function CommandMenu({
  query,
  items,
  total,
  active,
  status,
  error,
  onRetry,
  onHover,
  onPick,
}: {
  /** What's typed after the `/`. */
  query: string;
  /** The commands matching `query`. */
  items: CommandInfo[];
  /** How many commands the user has at all, to tell "none yet" from "none match". */
  total: number;
  active: number;
  status: "pending" | "error" | "success";
  error: string | null;
  onRetry: () => void;
  onHover: (index: number) => void;
  onPick: (command: CommandInfo) => void;
}) {
  const list = useRef<HTMLUListElement>(null);

  // Keep the highlighted option in view as the arrow keys move past the visible ones.
  useEffect(() => {
    list.current?.querySelector(`#${commandOptionId(active)}`)?.scrollIntoView({ block: "nearest" });
  }, [active]);

  return (
    <div className="absolute inset-x-0 bottom-full z-20 mb-2 flex max-h-72 flex-col border bg-popover text-popover-foreground shadow-[0_8px_24px_rgb(0_0_0/.35)]">
      <div className="flex items-center justify-between border-b bg-muted px-3 py-1.5 font-mono text-[10.5px] tracking-[0.06em] text-muted-foreground uppercase">
        <span>Commands</span>
        <span className="hidden sm:inline">↑↓ move · Enter pick · Esc close</span>
      </div>
      {status === "pending" ? (
        <p role="status" className="flex items-center gap-2 px-3 py-3 text-sm text-muted-foreground">
          <Loader2 className="size-4 animate-spin" />
          Loading your commands…
        </p>
      ) : status === "error" ? (
        <div role="alert" className="flex items-center justify-between gap-3 px-3 py-2.5 text-sm">
          <span className="flex items-center gap-2 text-pretty text-destructive">
            <CircleAlert className="size-4 shrink-0" />
            Couldn&apos;t load your commands: {error}
          </span>
          {/* Mouse down would move focus out of the textarea; keep it there. */}
          <Button size="sm" variant="outline" onMouseDown={(e) => e.preventDefault()} onClick={onRetry}>
            <RotateCw data-icon="inline-start" />
            Retry
          </Button>
        </div>
      ) : items.length === 0 ? (
        <div className="flex flex-col gap-1 px-3 py-3 text-sm">
          <p className="text-pretty text-muted-foreground">
            {total === 0 ? (
              <>No commands yet. Save a prompt you use often as a template, then type /its-name here.</>
            ) : (
              <>
                No command named <span className="font-mono text-foreground">/{query}</span>. To send it as plain text,
                start with a space.
              </>
            )}
          </p>
        </div>
      ) : (
        <ul
          ref={list}
          id={COMMAND_MENU_ID}
          role="listbox"
          aria-label="Commands"
          className="min-h-0 flex-1 overflow-y-auto py-1"
        >
          {items.map((command, index) => (
            <li
              key={command.name}
              id={commandOptionId(index)}
              role="option"
              aria-selected={index === active}
              // No transition: the arrow keys move this highlight, and it must keep up with them (DESIGN.md "Motion").
              className={cn(
                "flex cursor-pointer items-baseline gap-2 px-3 py-1.5 text-sm",
                index === active && "bg-accent shadow-[inset_2px_0_0_var(--primary)]",
              )}
              onMouseDown={(e) => e.preventDefault()}
              onMouseMove={() => onHover(index)}
              onClick={() => onPick(command)}
            >
              {command.kind === "skill" ? (
                <BookOpen className="size-3.5 shrink-0 self-center text-muted-foreground" strokeWidth={1.75} />
              ) : (
                <FileText className="size-3.5 shrink-0 self-center text-muted-foreground" strokeWidth={1.75} />
              )}
              <span className="shrink-0 font-mono text-xs font-semibold">/{command.name}</span>
              {command.argument_hint && (
                <span className="shrink-0 font-mono text-xs text-muted-foreground">{command.argument_hint}</span>
              )}
              <span className="truncate text-xs text-muted-foreground">{command.description}</span>
            </li>
          ))}
        </ul>
      )}
      <div className="border-t px-1 py-1">
        <Link
          href="/templates"
          className="flex items-center gap-2 px-2 py-1.5 text-xs text-muted-foreground transition-colors duration-150 hover:bg-accent hover:text-foreground"
          onMouseDown={(e) => e.preventDefault()}
        >
          <Plus className="size-3.5" strokeWidth={1.75} />
          {total === 0 ? "Make your first template" : "Manage templates"}
        </Link>
      </div>
    </div>
  );
}
