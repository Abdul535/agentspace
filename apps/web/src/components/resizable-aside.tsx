"use client";

// A chat side panel (<aside>) the user can widen or narrow by dragging its left edge; each panel remembers its width.
import { type ComponentProps, type KeyboardEvent, type PointerEvent, useRef, useState } from "react";
import { PANEL_ENTER } from "@/lib/motion";
import { cn } from "@/lib/utils";
import { Tooltip, TooltipContent, TooltipTrigger } from "@/components/ui/tooltip";

const MIN_WIDTH = 280;
// Room the chat column keeps beside the panel, so dragging can't squeeze the conversation away.
const CHAT_MIN_WIDTH = 320;
const KEY_STEP = 16;
const KEY_STEP_LARGE = 64;

// Clamps a wanted panel width between the panel minimum and what its row can give without crushing the chat.
export function clampPanelWidth(wanted: number, rowWidth: number): number {
  const max = Math.max(MIN_WIDTH, rowWidth - CHAT_MIN_WIDTH);
  return Math.round(Math.min(Math.max(wanted, MIN_WIDTH), max));
}

// Reads a saved width; storage can be blocked (private mode) or hold junk, and both mean "use the default".
function readWidth(key: string): number | null {
  try {
    const value = Number(localStorage.getItem(key));
    return Number.isFinite(value) && value >= MIN_WIDTH ? value : null;
  } catch {
    return null;
  }
}

// Saves a width, or forgets it with null; a blocked storage only costs the memory, not the resize.
function writeWidth(key: string, width: number | null) {
  try {
    if (width === null) localStorage.removeItem(key);
    else localStorage.setItem(key, String(width));
  } catch {}
}

// The aside plus its drag handle. Until the user resizes it, the panel keeps the responsive widths from className.
export function ResizableAside({
  panel,
  enter = true,
  className,
  style,
  children,
  ...props
}: ComponentProps<"aside"> & {
  panel: string;
  /** Plays the entrance as the panel shows; off where a placeholder already played it (the terminal's first show). */
  enter?: boolean;
}) {
  const storageKey = `agentspace.panel-width.${panel}`;
  // Panels mount only after a click, on the client, so reading storage here can't mismatch the server render.
  const [width, setWidth] = useState<number | null>(() =>
    typeof window === "undefined" ? null : readWidth(storageKey),
  );
  const [dragging, setDragging] = useState(false);
  const asideRef = useRef<HTMLElement>(null);
  const drag = useRef<{ startX: number; startWidth: number } | null>(null);
  const panelId = props.id;

  // The row the aside sits in; its width bounds how wide the panel may grow.
  function rowWidth() {
    return asideRef.current?.parentElement?.getBoundingClientRect().width ?? window.innerWidth;
  }

  function currentWidth() {
    return asideRef.current?.getBoundingClientRect().width ?? MIN_WIDTH;
  }

  function commit(next: number | null) {
    setWidth(next);
    writeWidth(storageKey, next);
  }

  function onPointerDown(event: PointerEvent<HTMLDivElement>) {
    if (event.button !== 0) return;
    event.preventDefault();
    // Capture keeps the drag going when the pointer crosses the preview's iframe, which would otherwise eat the moves.
    event.currentTarget.setPointerCapture(event.pointerId);
    drag.current = { startX: event.clientX, startWidth: currentWidth() };
    setDragging(true);
    document.documentElement.dataset.panelResizing = "";
  }

  function onPointerMove(event: PointerEvent<HTMLDivElement>) {
    if (!drag.current) return;
    // The handle is on the left edge, so moving left makes the panel wider.
    setWidth(clampPanelWidth(drag.current.startWidth + drag.current.startX - event.clientX, rowWidth()));
  }

  // Ends a drag on release, or when the browser takes the pointer away (a cancel); either way the width so far stays.
  function onPointerEnd() {
    if (!drag.current) return;
    drag.current = null;
    setDragging(false);
    delete document.documentElement.dataset.panelResizing;
    writeWidth(storageKey, Math.round(currentWidth()));
  }

  function onKeyDown(event: KeyboardEvent<HTMLDivElement>) {
    const step = event.shiftKey ? KEY_STEP_LARGE : KEY_STEP;
    const base = currentWidth();
    if (event.key === "ArrowLeft") commit(clampPanelWidth(base + step, rowWidth()));
    else if (event.key === "ArrowRight") commit(clampPanelWidth(base - step, rowWidth()));
    else if (event.key === "Home") commit(MIN_WIDTH);
    else if (event.key === "End") commit(clampPanelWidth(Infinity, rowWidth()));
    else if (event.key === "Enter") commit(null);
    else return;
    event.preventDefault();
  }

  return (
    <aside
      {...props}
      ref={asideRef}
      className={cn("relative", enter && PANEL_ENTER, className)}
      // flex-shrink lets the panel give way when the window narrows below a saved width, down to its minimum.
      style={width === null ? style : { ...style, width, minWidth: MIN_WIDTH, flexShrink: 1 }}
    >
      <Tooltip>
        <TooltipTrigger asChild>
          <div
            role="separator"
            aria-orientation="vertical"
            aria-label="Resize panel"
            aria-controls={panelId}
            aria-valuemin={MIN_WIDTH}
            aria-valuenow={width ?? undefined}
            tabIndex={0}
            data-dragging={dragging || undefined}
            onPointerDown={onPointerDown}
            onPointerMove={onPointerMove}
            onPointerUp={onPointerEnd}
            onPointerCancel={onPointerEnd}
            onLostPointerCapture={onPointerEnd}
            onDoubleClick={() => commit(null)}
            onKeyDown={onKeyDown}
            className="group absolute inset-y-0 -left-1 z-20 w-2 cursor-col-resize touch-none outline-none"
          >
            {/* The visible line sits over the panel's own border and lights up on hover, focus and drag. */}
            <span
              aria-hidden
              className="absolute inset-y-0 left-1/2 w-px -translate-x-1/2 bg-transparent transition-[background-color,width] duration-150 group-hover:w-0.5 group-hover:bg-input group-focus-visible:w-0.5 group-focus-visible:bg-primary group-data-dragging:w-0.5 group-data-dragging:bg-primary motion-reduce:transition-none"
            />
          </div>
        </TooltipTrigger>
        {!dragging && (
          <TooltipContent side="left" sideOffset={6}>
            Drag to resize · double-click to reset
          </TooltipContent>
        )}
      </Tooltip>
      {children}
    </aside>
  );
}
