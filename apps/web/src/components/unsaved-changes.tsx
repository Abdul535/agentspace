"use client";

// Unsaved edits never vanish silently: the one pattern every edit form on the settings pages follows.

import { X } from "lucide-react";
import { type KeyboardEvent, type ReactElement, useRef, useState } from "react";
import { flushSync } from "react-dom";

import { Button } from "@/components/ui/button";
import { Tooltip, TooltipContent, TooltipTrigger } from "@/components/ui/tooltip";
import { cn } from "@/lib/utils";

/** Why New, Edit or Duplicate waits while another form on the page has changes it hasn't saved. */
export const FINISH_OPEN_EDIT = "Save or cancel the open edit first";

/**
 * How a form closes: `cancel` for its Cancel, X and Esc closes at once when nothing changed, else asks
 * "Discard your changes?" (`asking`), answered with `keep` or `discard`.
 */
export function useUnsavedChanges({
  dirty,
  saving = false,
  onClose,
}: {
  dirty: boolean;
  /** While a save is on its way, closing waits for it: the save decides what happens next. */
  saving?: boolean;
  onClose: () => void;
}) {
  const [asking, setAsking] = useState(false);
  // Where focus was when the question appeared, so "Keep editing" puts it back.
  const returnTo = useRef<HTMLElement | null>(null);
  // The form's Cancel button: where focus goes back when the question took its place.
  const cancelButton = useRef<HTMLButtonElement | null>(null);

  // Cancel, X or Esc.
  function cancel() {
    if (saving) return;
    if (!dirty) return onClose();
    returnTo.current = document.activeElement instanceof HTMLElement ? document.activeElement : null;
    setAsking(true);
  }

  // "Keep editing": the question goes, and focus returns to the field or button it came from.
  function keep() {
    // Rendered now, so a Cancel button the question replaced is back in the page before it takes focus.
    flushSync(() => setAsking(false));
    const target = returnTo.current?.isConnected ? returnTo.current : cancelButton.current;
    target?.focus();
  }

  // Esc anywhere in the form: asks first (or, while asking, keeps editing).
  function onKeyDown(event: KeyboardEvent<HTMLElement>) {
    if (event.key !== "Escape" || event.nativeEvent.isComposing) return;
    // React bubbles a portaled popover's keys up to here too; its Esc only closes itself.
    if (!event.currentTarget.contains(event.target as Node)) return;
    event.preventDefault();
    if (asking) keep();
    else cancel();
  }

  // For a dialog's content: Escape and a click outside ask first when there are changes, instead of closing it.
  const dialog = {
    onEscapeKeyDown(event: Event) {
      if (!dirty && !saving) return;
      event.preventDefault();
      if (asking) keep();
      else cancel();
    },
    onPointerDownOutside(event: Event) {
      if (!dirty && !saving) return;
      event.preventDefault();
      cancel();
    },
    // Focus leaving for another window or a browser prompt never closes a form with changes.
    onInteractOutside(event: Event) {
      if (dirty || saving) event.preventDefault();
    },
  };

  // A callback ref for the form's Cancel button (`ref={cancelButton}`), so "Keep editing" can focus it.
  // Destructure the hook's result: the React Compiler reads `closing.cancelButton` as a ref read during render.
  function cancelButtonRef(node: HTMLButtonElement | null) {
    cancelButton.current = node;
  }

  return { asking, cancel, keep, discard: onClose, onKeyDown, cancelButton: cancelButtonRef, dialog };
}

/**
 * A dialog's X in place of the built-in one (which closes without asking): pass the form's `cancel`.
 * While `waits` is set (a save on its way) it is disabled and says why.
 */
export function DialogCloseButton({ waits, onClick }: { waits: string | null; onClick: () => void }) {
  return (
    <Tooltip>
      {/* A span keeps the tooltip working while the button is disabled; it also carries the corner position. */}
      <TooltipTrigger asChild>
        <span tabIndex={waits ? 0 : undefined} className="absolute top-2 right-2">
          <Button type="button" variant="ghost" size="icon-sm" onClick={onClick} disabled={waits !== null}>
            <X />
            <span className="sr-only">Close</span>
          </Button>
        </span>
      </TooltipTrigger>
      <TooltipContent side="left">{waits ?? "Close"}</TooltipContent>
    </Tooltip>
  );
}

/** The question in place of a form's Cancel and Save: discard, or keep editing (focus starts on the safe choice). */
export function DiscardChanges({
  onKeep,
  onDiscard,
  className,
}: {
  onKeep: () => void;
  onDiscard: () => void;
  className?: string;
}) {
  return (
    <div
      role="group"
      aria-label="Discard your changes?"
      className={cn("flex flex-wrap items-center justify-end gap-2", className)}
    >
      <span className="mr-auto text-sm text-pretty">Discard your changes?</span>
      <Button type="button" variant="ghost" size="sm" onClick={onKeep} autoFocus>
        Keep editing
      </Button>
      <Button type="button" variant="destructive" size="sm" onClick={onDiscard}>
        Discard
      </Button>
    </div>
  );
}

/** A button that may have to wait: disabled, with the reason in a tooltip on hover and focus, while `reason` is set. */
export function Waits({ reason, children }: { reason: string | null; children: ReactElement }) {
  // The same tree with or without a reason: swapping wrappers would remount the button and drop its focus.
  return (
    <Tooltip>
      {/* A span keeps the tooltip working: a disabled button gets no hover or focus events. Focused, it opens the
          tooltip, which Radix links to it as its description. */}
      <TooltipTrigger asChild>
        <span tabIndex={reason ? 0 : undefined}>{children}</span>
      </TooltipTrigger>
      {reason && <TooltipContent side="top">{reason}</TooltipContent>}
    </Tooltip>
  );
}
