"use client";

import { useEffect, useLayoutEffect, useRef, useState } from "react";

import { RELEASE_EVENT } from "@/lib/motion";

// How far from the very bottom still counts as at it: room for fractional scroll positions, not for reading.
const AT_BOTTOM_PX = 4;
// Keys that scroll a focused transcript up; pressing one means the reader wants to look back.
const SCROLL_UP_KEYS = new Set(["ArrowUp", "PageUp", "Home"]);

/**
 * Keeps a scrolling transcript on its newest content while the reader is at the bottom, and leaves them alone once
 * they scroll up. It opens at the bottom, follows anything that grows (streamed text, a tool's output, an image
 * loading), and `jumpToLatest` brings a reader who scrolled up back down. Pass the refs to the scrolling element and
 * to the content inside it.
 *
 * Whatever grows or shrinks above the first message shown (older messages loading, the row that loads them), that
 * message stays where it was on screen, so the reader doesn't lose their place (ADR-077). Messages mark their place
 * with `data-seq`; the rows of an opened tool group have marks of their own (ADR-105). The scroller needs `overflow-anchor: none`: the browser's own anchoring would add its shift to ours,
 * and skips a scroller at the very top, where loading older messages starts.
 */
export function useStickToBottom() {
  const [scroller, setScroller] = useState<HTMLElement | null>(null);
  const [content, setContent] = useState<HTMLElement | null>(null);
  // A ref for the observers, which run outside React; state for drawing "Jump to latest".
  const pinned = useRef(true);
  const [atBottom, setAtBottom] = useState(true);
  // Where the scroll position last stood, so a scroll event can tell a move up from text that grew underneath.
  const lastTop = useRef(0);
  // The first message on the page at the last render, and how far down the content it sat.
  const anchor = useRef<{ seq: string; top: number } | null>(null);

  // After every render and before paint, so the reader never sees a frame of older messages pushing theirs down. Not
  // only when the oldest message changes: the messages can first appear a render after they load.
  useLayoutEffect(() => {
    if (!scroller || !content) return;
    // How far down the scrolled content an element sits, whatever the scroll position.
    const depth = (el: HTMLElement) =>
      el.getBoundingClientRect().top - scroller.getBoundingClientRect().top + scroller.scrollTop;
    const before = anchor.current;
    const moved = before && content.querySelector<HTMLElement>(`[data-seq="${before.seq}"]`);
    const shift = before && moved ? depth(moved) - before.top : 0;
    if (shift !== 0) scroller.scrollBy({ top: shift, behavior: "instant" });
    const first = content.querySelector<HTMLElement>("[data-seq]");
    anchor.current = first ? { seq: first.dataset.seq ?? "", top: depth(first) } : null;
    // Followed here too: a panel under the transcript that goes and comes back within a frame changes no size the
    // observer sees, but the browser moved the scroll position up for it, which would read as the reader's move.
    if (pinned.current) {
      scroller.scrollTo({ top: scroller.scrollHeight, behavior: "instant" });
      lastTop.current = scroller.scrollTop;
    }
  });

  useEffect(() => {
    if (!scroller || !content) return;
    const el = scroller;
    // Content that all fits has nothing below to jump to, even while it isn't followed.
    const fits = () => el.scrollHeight <= el.clientHeight;
    // Only a change re-renders, not every scroll event.
    const setPinned = (next: boolean) => {
      if (pinned.current === next) return;
      pinned.current = next;
      setAtBottom(next || fits());
    };
    lastTop.current = el.scrollTop;
    // How tall the content last was, to tell it shrinking from it growing.
    let lastHeight = el.scrollHeight;
    // Runs after layout and before paint, so following never shows a frame of the old position.
    const follow = new ResizeObserver(() => {
      // Content that shrank can put the reader back at the bottom with no scroll event to say so. Growth can't: a tool
      // group opening in a short chat would be followed again from its first frame.
      const height = el.scrollHeight;
      if (height < lastHeight && height - el.scrollTop - el.clientHeight < AT_BOTTOM_PX) setPinned(true);
      lastHeight = height;
      setAtBottom(pinned.current || fits());
      if (pinned.current) el.scrollTop = el.scrollHeight;
      lastTop.current = el.scrollTop;
    });
    follow.observe(content);
    follow.observe(el);
    // The very bottom pins; only a move up unpins. New output can land between our own scroll and its event and
    // leave a gap, but the reader didn't move, so that keeps following.
    const onScroll = () => {
      const top = el.scrollTop;
      if (el.scrollHeight - top - el.clientHeight < AT_BOTTOM_PX) setPinned(true);
      else if (top < lastTop.current) setPinned(false);
      lastTop.current = top;
    };
    // Scrolling up unpins at once, before new output could pull the reader back down mid-gesture.
    const onWheel = (event: WheelEvent) => event.deltaY < 0 && setPinned(false);
    const onKey = (event: KeyboardEvent) => SCROLL_UP_KEYS.has(event.key) && setPinned(false);
    // A smooth scroll up from code (revealCard) would be cut short by the next follow, so it releases first; so does a
    // tool group opening, to keep its line in view.
    const onRelease = () => setPinned(false);
    el.addEventListener("scroll", onScroll, { passive: true });
    el.addEventListener("wheel", onWheel, { passive: true });
    el.addEventListener("keydown", onKey);
    el.addEventListener(RELEASE_EVENT, onRelease);
    return () => {
      follow.disconnect();
      el.removeEventListener("scroll", onScroll);
      el.removeEventListener("wheel", onWheel);
      el.removeEventListener("keydown", onKey);
      el.removeEventListener(RELEASE_EVENT, onRelease);
    };
  }, [scroller, content]);

  // Back to the newest content and following it again: after the reader's own send, or from "Jump to latest".
  function jumpToLatest() {
    pinned.current = true;
    setAtBottom(true);
    scroller?.scrollTo({ top: scroller.scrollHeight });
  }

  return { scrollerRef: setScroller, contentRef: setContent, atBottom, jumpToLatest };
}
