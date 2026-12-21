# ADR-073 — Motion: shared tokens, CSS only, instant where it's frequent

- **Status:** Accepted
- **Date:** 2026-12-21
- **Deciders:** Project owner

## Context
The owner asked for subtle animations that make the app feel snappier ("like snapping"), with Framer Motion allowed but not
required. An audit against Emil Kowalski's animation skills (`.agents/skills/find-animation-opportunities`,
`improve-animations`) found the motion already restrained but untuned: no easing or duration tokens, so every transition
used Tailwind's slow-starting default curve; buttons dropped 1px instead of the `scale(0.97)` press DESIGN.md asks for;
tooltips slid 8px on every hover; the `/` and `@` menu highlight faded behind the arrow keys; reduced-motion users lost
whole fades instead of only the movement. DESIGN.md (ADR-020) gave motion one line.

## Decision
- Motion tokens live in `apps/web/src/app/globals.css` under `@theme static`: a strong `--ease-out`
  (`cubic-bezier(0.23, 1, 0.32, 1)`) for entering, leaving and pressing; a strong `--ease-in-out`
  (`cubic-bezier(0.77, 0, 0.175, 1)`) for things moving on screen; `ease` as the default for color changes; durations
  by role (`press` 160ms, `move` 200ms, `exit` 100ms). DESIGN.md's Motion section is the table and the rules.
- One `pressable` utility gives every button the 97% press; popover triggers are exempt.
- Frequency decides: keyboard-driven and 100-times-a-day changes are instant; occasional ones (panels, dialogs, approval
  cards) get short entrances; selections that move (the thinking level, the Files tabs) slide instead of blinking.
- Reduced motion is one global rule: tw-animate-css slides and zooms are zeroed, fades stay.
- No motion library. CSS transitions, tw-animate-css (already installed) and the Web Animations API cover every case we
  kept.

## Alternatives considered
- **Motion (formerly Framer Motion)** — springs, layout and exit animations for free, but about 30 KB of JavaScript, and
  its layout animations run on the main thread while the transcript streams. Nothing we kept needs it; the cases that
  would (a thumbnail-to-image morph, drag to reorder, animated height exits) were rejected on their own merits.
- **Per-component values** — what we had: every component picked its own duration and curve, and they drifted.
- **Animating more** (a sliding sidebar selection, staggered settings lists, entering messages) — rejected: they're
  either core navigation used all day, or follow pressing Enter, where any delay reads as lag.

## Consequences
- New motion uses the tokens and DESIGN.md's rules; a new curve or duration is added there first, like a color.
- A future gesture (a mobile drawer, drag to reorder) is the point to revisit a motion library.
- `ease-out` now means the strong curve everywhere, including in tw-animate-css entrances that set it.
