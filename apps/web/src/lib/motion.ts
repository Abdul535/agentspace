// Shared entrance classes (DESIGN.md "Motion"), so each kind of entrance is tuned in one place. Reduced motion keeps
// the fade and drops the travel, through the rule in globals.css.

/** A side panel opening beside the chat (Files, Activity, Context, Preview, Terminal): fades in and settles 8px. */
export const PANEL_ENTER = "animate-in fade-in slide-in-from-right-2 duration-150 ease-out";

/** A panel docking above the message box (to-dos, background tasks, previews, a playbook): fades in and rises 4px. */
export const DOCK_ENTER = "animate-in fade-in slide-in-from-bottom-1 duration-200 ease-out";

/** DESIGN.md's move timing (200ms on the strong ease-in-out) for the Web Animations API, which can't read CSS variables. */
export const MOVE_TIMING: KeyframeAnimationOptions = { duration: 200, easing: "cubic-bezier(0.77, 0, 0.175, 1)" };

/** Sent (bubbling) from inside a chat that follows new output (useStickToBottom), to make it stop: before a scroll up, or as a
 * tool group opens (ADR-105). */
export const RELEASE_EVENT = "stick-to-bottom:release";

// How long the page must sit still before revealCard counts a scroll as settled.
const SETTLE_MS = 100;

// The nearest ancestor that scrolls: its box is what "in view" means for a card inside it.
export function scrollParent(el: HTMLElement): HTMLElement | null {
  for (let parent = el.parentElement; parent; parent = parent.parentElement) {
    if (/auto|scroll/.test(getComputedStyle(parent).overflowY)) return parent;
  }
  return null;
}

/**
 * Scrolls a card in the chat into view unless it's already all there, then rings it in the focus color for a moment,
 * so the eye lands on it. Reduced motion jumps instead of sliding; the ring is only a fade, so it stays.
 */
export function revealCard(el: HTMLElement) {
  const box = el.getBoundingClientRect();
  const view = scrollParent(el)?.getBoundingClientRect() ?? { top: 0, bottom: window.innerHeight };
  if (box.top < view.top || box.bottom > view.bottom) {
    // A chat following new output would snap back down and cut this scroll short, so it lets go first.
    el.dispatchEvent(new Event(RELEASE_EVENT, { bubbles: true }));
    const reduce = window.matchMedia("(prefers-reduced-motion: reduce)").matches;
    el.scrollIntoView({ behavior: reduce ? "auto" : "smooth", block: "center" });
  }

  let timer: number | undefined;
  // Ring the card: hold a beat, then fade, so it's still there when the eye arrives.
  const ring = () => {
    window.removeEventListener("scroll", onScroll, { capture: true });
    const color = getComputedStyle(el).getPropertyValue("--ring").trim();
    const frame = { outlineStyle: "solid", outlineWidth: "2px", outlineOffset: "-2px" };
    el.animate(
      [
        { ...frame, outlineColor: color },
        { ...frame, outlineColor: color, offset: 0.35, easing: "ease" },
        { ...frame, outlineColor: "transparent" },
      ],
      { duration: 900 },
    );
  };
  // Each scroll event pushes the ring back until the scroll settles; with nothing to scroll it starts at once.
  const onScroll = () => {
    window.clearTimeout(timer);
    timer = window.setTimeout(ring, SETTLE_MS);
  };
  window.addEventListener("scroll", onScroll, { capture: true, passive: true });
  timer = window.setTimeout(ring, SETTLE_MS);
}
