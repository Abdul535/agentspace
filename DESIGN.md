# DESIGN.md: agentspace "Workshop" design system

The visual rules for `apps/web`. Read this before building or restyling UI. Inspired by industrial catalogs like McMaster-Carr: simple, boxy and dense, made modern with a graphite dark theme and one safety-yellow accent.

## Principles

1. **Boxes and lines, not shadows.** Structure comes from 1px borders and flat fills. Nothing floats except overlays (dialogs, popovers).
2. **Square corners.** Radius is `0` everywhere. The only round things are status dots.
3. **One accent, used sparingly.** Safety yellow marks the single most important action or state on screen: the primary button, focus, the selected item, the active run. If everything is yellow, nothing is.
4. **Dense but readable.** Small text (13px base), tight padding, tabular numbers. A screen should show a lot without feeling cramped.
5. **Labels speak mono.** Small uppercase mono text names things (section labels, roles, metadata). Content stays in the sans font.

## Themes

Dark is the default. Light mode follows the OS setting and can be toggled. Both themes share every rule below; only the color values change.

## Color palette

Tokens use shadcn's names, so the components in `src/components/ui/` pick them up without changes. Note that shadcn's `accent` is the **hover fill**, not the brand color. The brand yellow is `primary`.

| Token | Dark | Light | Used for |
|---|---|---|---|
| `--background` | `#141414` | `#f4f4f2` | Page |
| `--card` / `--popover` | `#1c1c1c` | `#ffffff` | Panels, cells, inputs, overlays |
| `--foreground` | `#ececec` | `#141414` | Body text |
| `--muted` | `#222222` | `#efefec` | Header strips, table heads |
| `--muted-foreground` | `#9a9a9a` | `#6b6b6b` | Secondary text, labels |
| `--accent` | `#262626` | `#f6f6f3` | Hover / selected fill |
| `--secondary` | `#262626` | `#efefec` | Secondary buttons |
| `--border` | `#2e2e2e` | `#dcdcd8` | Hairlines between boxes |
| `--input` | `#454545` | `#b5b5b0` | Input and button outlines (stronger) |
| `--primary` | `#f5c518` | `#f5c518` | Primary button, selection bar, top stripe |
| `--primary-foreground` | `#111111` | `#111111` | Text on yellow |
| `--link` | `#f5c518` | `#8a6d00` | Yellow **text** (links, "done" marks) |
| `--ring` | `#f5c518` | `#f5c518` | Focus outline |
| `--destructive` | `#f87171` | `#c62828` | Delete, errors |
| `--success` | `#7bd88f` | `#1f6f3a` | Connected, passed |
| `--success-surface` | `#1f3324` | `#e4efe6` | Badge fill behind success text |
| `--sidebar` | `#0d0d0d` | `#ffffff` | App sidebar and top bar |

**Why `--link` exists:** bright yellow reads well on graphite but fails contrast as text on white. Light mode fills with `#f5c518` but writes with the deeper `#8a6d00`. Never use `text-primary` for text; use `text-link`.

**Red is only for danger.** Don't use it for emphasis or branding.

**Charts:** `--chart-1` yellow `#f5c518`, `--chart-2` blue `#3b82f6`, `--chart-3` lime `#a3e635`, `--chart-4` orange `#ff6a13`, `--chart-5` gray `#9a9a9a`.

## Typography

| Role | Font | Size / weight |
|---|---|---|
| Page title | Geist | 18px / 700, tracking -0.01em |
| Section heading | Geist | 12–13px / 700, with a 1px rule underneath |
| Body, UI | Geist | 13px / 400, line-height 1.5 |
| Item title, button | Geist | 12.5px / 600 |
| Label, metadata | Geist Mono | 10.5px / 400, uppercase, tracking 0.06em, muted |
| Code, tool calls, paths | Geist Mono | 11.5–12px |

Use `tabular-nums` wherever numbers line up (counts, tables, timings).

## Spacing, radius, borders

- **Spacing scale:** 4, 6, 8, 10, 14, 16, 24px. Cells and table rows pad 5–10px; panels pad 14px.
- **Radius:** `--radius: 0`. Status dots are the only exception (`rounded-full`).
- **Borders:** 1px solid `--border` between boxes; `--input` for controls. Dashed `--input` for tool-call boxes, to show they come from the machine and not the person.
- **Grids share borders:** adjacent cells draw one line between them, never two (top/left on the grid, right/bottom on each cell).
- **Elevation:** none on the page. Dialogs and popovers get one soft shadow (`0 8px 24px rgb(0 0 0 / .35)`) plus a border.

## Motion

Short and quiet. Motion answers the user (a press, a panel opening, a choice moving) and never decorates. The tokens live in `globals.css` (`@theme static`); ADR-073 has the reasoning.

| Token | Value | Class | Used for |
|---|---|---|---|
| `--ease-out` | `cubic-bezier(0.23, 1, 0.32, 1)` | `ease-out` | Anything entering, leaving or answering a press |
| `--ease-in-out` | `cubic-bezier(0.77, 0, 0.175, 1)` | `ease-in-out` | Something on screen moving to a new place |
| default curve | `ease` | none needed | Color and background changes |
| default duration | 150ms | none needed | Colors, popovers, panels opening |
| `--transition-duration-press` | 160ms | `duration-press` | The press |
| `--transition-duration-move` | 200ms | `duration-move` | Sliding indicators, dialogs, progress bars |
| `--transition-duration-exit` | 100ms | `duration-exit` | Anything leaving |
| tooltip | 125ms | `duration-125` | Tooltips |

- **Press:** anything pressable shrinks to 97% (the `pressable` utility; `Button` has it). Popover triggers don't, since their popover is placed from the trigger's box.
- **Instant on purpose:** keyboard-driven and high-frequency changes don't animate: the `/` and `@` menu highlight, list navigation, sending a message, switching chats, switching the theme (its color fades are held off for that one frame). A selection picked with the keyboard snaps; picked with the pointer, it slides.
- **What moves:** only `transform`, `opacity` and `clip-path` (height for collapsibles, which stay as they are).
- **Where from:** popovers and tooltips grow out of their trigger (Radix's transform origin); dialogs stay centered.
- **How:** enter on `ease-out`, leave faster with `duration-exit`. Never `ease-in`, never from `scale(0)`, no bounce.
- **Entrances** (a docked panel, a side panel, an approval card) fade in and travel 4–8px. A selection that changes place (the thinking level, the Files tabs) slides on `ease-in-out`.
- **Reduced motion keeps fades and drops movement:** a rule in `globals.css` zeroes every tw-animate-css slide and zoom; other motion uses `motion-reduce:` to fall back to a fade or nothing.
- **No motion library:** CSS transitions, tw-animate-css and, rarely, the Web Animations API cover it.

Patterns already built; reuse them rather than starting over:

| Need | Pattern | Where |
|---|---|---|
| A panel opens beside the chat or docks above the message box | `PANEL_ENTER` / `DOCK_ENTER` | `lib/motion.ts` |
| A selection slides between segments | A copy of the row drawn as selected, clipped to the current one with `clip-path: inset()`, so each label turns dark as the yellow reaches it | Thinking level, `model-picker.tsx` |
| A bar moves between two tabs | Each tab's bar scales from the side nearest the other tab | Files tabs, `files-panel.tsx` |
| One button changes job | Stack the icons; hidden ones sit at `scale-25 opacity-0 blur-[4px]` | Send ↔ Stop, `composer.tsx` |
| Point at something in the chat | `revealCard()`: scroll it into view unless it's all there already, then ring it in `--ring`, held a beat and faded | Context panel → output card |
| Keep streaming output in view | `useStickToBottom`: follows only while the reader is at the bottom; only a move up lets go (new output growing under it doesn't), then "Jump to latest". Code that scrolls the chat up dispatches `RELEASE_EVENT` first | `chat.tsx` |
| A progress bar fills | `scaleX` from `origin-left`, never `width` | To-dos, context window |

## Components

**Top bar / sidebar:** `--sidebar` fill, 1px bottom (or right) border, and a **3px yellow stripe** across the very top of the app. The stripe is the brand mark; don't repeat it elsewhere.

**Button**
- *Primary:* yellow fill, `#111` text, 600 weight. At most one per view.
- *Default/outline:* `--card` fill, `--input` border, `--accent` on hover.
- *Ghost:* no border until hover. Use it in toolbars and lists.
- *Destructive:* outline style with `--destructive` text; fills red only in the confirm step.
- Height 28–32px, padding 6px × 12px, square corners.

**Input / textarea:** `--card` fill, `--input` border. On focus, a 2px `--ring` outline inset by 1px, so the box doesn't change size.

**Badge:** mono 10.5px, 2px × 6px padding, square. Neutral = `--input` border. Status = tinted surface fill (`--success-surface` with `--success` text) and no border.

**Category grid / list cell:** a bordered cell with a 34px square icon box, a 600-weight `--link` title, and a muted count below it. Hover = `--accent` fill. Selected = `--accent` fill plus a 2px yellow bar on the left (`box-shadow: inset 2px 0 0 var(--primary)`).

**Table:** every cell bordered. Head row on `--muted` with muted 11px 600 labels. Rows on `--card`, hover `--accent`, numbers tabular.

**Chat message:** a bordered box with a header strip (`--muted`) holding the mono role label on the left and timing on the right. The body is padded 8px.

**Tool calls:** calls in a row are one closed, dashed line (ADR-105, `tool-steps.tsx`): the tools and how often each ran on the left (`bash ×4 · write ×2`); a spinner while working and `2 failed` in `--destructive` on the right. Opened, one row per call with its command or path, each folding open to its output. A call the user must see or answer (approval, subagent, shown file, saved memory) keeps its own card.

**Dialog / popover:** `--popover` fill, 1px border, the overlay shadow, square corners. Title in the page-title style.

**Icons:** lucide-react at 16px with stroke width 1.75, in `currentColor`.

## Do / don't

- Do separate things with lines and fills. Don't add shadows or rounded cards.
- Do keep yellow for one thing per view. Don't use yellow text on light backgrounds; use `--link`.
- Do use mono uppercase for labels. Don't use it for sentences.
- Don't add new colors in components. Add a token here first.

## Implementation notes

- Tokens live in `apps/web/src/app/globals.css`: `:root` holds the light values and `.dark` the dark ones. `--link`, `--success` and `--success-surface` are new and need `--color-*` entries in `@theme inline`.
- Dark by default: render `<html class="dark">`; a theme toggle removes the class and follows the OS setting.
- Set `--radius: 0`: every `rounded-*` class (and the `min()`/`calc()` ones in shadcn components) reads it, so all corners go square with no component edits. `rounded-full` doesn't read it and stays round, which is intended for dots and switches.
- Replace hard-coded palette colors with tokens: `text-emerald-600` in `components/mcp/mcp-servers.tsx` → `text-success`.
- Fonts: keep the Geist and Geist Mono already loaded in `layout.tsx`.
