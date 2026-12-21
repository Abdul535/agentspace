"use client";

import { useLayoutEffect, useRef } from "react";

import { MOVE_TIMING } from "@/lib/motion";

// A row's top inside its list as drawn: scrolling the page doesn't change it, a slide still running does.
function topIn(row: HTMLElement): number {
  return row.getBoundingClientRect().top - (row.parentElement?.getBoundingClientRect().top ?? 0);
}

/**
 * Lets reordered list rows travel to their new places instead of swapping in place (FLIP). Give each row
 * `ref={track(key)}` and call `measure()` just before reordering or removing rows. Focus in a moved row stays there.
 */
export function useFlip() {
  const rows = useRef(new Map<string, HTMLElement>());
  // Where each row was drawn when measure() ran, and what had focus; null when no change is pending.
  const pending = useRef<{ tops: Map<string, number>; focused: HTMLElement | null } | null>(null);

  // After the change renders, before it paints: each row starts where it was and slides to where it is now.
  useLayoutEffect(() => {
    const before = pending.current;
    if (!before) return;
    pending.current = null;
    // Moving a row in the page drops the focus inside it: put it back, on the tooltip wrapper if its button is now
    // disabled (moved to the end, say).
    const { focused } = before;
    if (focused?.isConnected && document.activeElement !== focused) {
      (focused.matches(":disabled") ? focused.closest<HTMLElement>("[tabindex]") : focused)?.focus();
    }
    if (window.matchMedia("(prefers-reduced-motion: reduce)").matches) return;
    for (const [key, row] of rows.current) {
      const from = before.tops.get(key);
      if (from === undefined) continue;
      // A slide still running would skew where the row sits now; the new one starts from where it was drawn.
      for (const running of row.getAnimations()) running.cancel();
      const dy = from - topIn(row);
      if (Math.abs(dy) >= 1) row.animate([{ transform: `translateY(${dy}px)` }, { transform: "none" }], MOVE_TIMING);
    }
  });

  return {
    // Call just before the change: notes where each row is drawn and what has focus.
    measure() {
      const active = document.activeElement;
      pending.current = {
        tops: new Map([...rows.current].map(([key, row]) => [key, topIn(row)])),
        focused: active instanceof HTMLElement && active !== document.body ? active : null,
      };
    },
    // A row's ref: keeps the map of rows current as rows mount and unmount.
    track: (key: string) => (row: HTMLElement | null) => {
      if (row) rows.current.set(key, row);
      else rows.current.delete(key);
    },
  };
}
