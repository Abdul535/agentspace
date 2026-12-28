# ADR-103 — A new chat opens on its first message, with no blank or skeleton in between

- **Status:** Accepted
- **Date:** 2026-12-28
- **Deciders:** Project owner

## Context

Sending the first message from the home page (ADR-097) went: the box spun while the chat was made and the message
queued, then `router.push` opened `/sessions/{id}`. That page reads its id from `params` inside a `<Suspense>` with no
fallback, so under Cache Components and Partial Prefetching its App Shell drew nothing while the server rendered the
rest: the whole chat area went blank. Then `Chat` mounted with an empty cache and showed skeletons until the chat and
its first page of messages came back, and only then the message just sent.

## Decision

1. **The page turns into the chat the moment Send is pressed.** The home page swaps its centered box for
   `ChatPlaceholder` (`components/chat/opening-chat.tsx`): laid out like `Chat`, with the message as typed at the top and the
   box at the bottom, read-only with Send spinning. No "Working…" line yet: it fades in late, so each swap of frame
   would replay it as a blink; the chat shows it once it attaches to the run. A refusal brings the centered box back
   with the message in it, as before.
2. **The chat's page has a fallback, never a blank.** `/sessions/[id]` shows `ChatPageFallback`: the same frame, with
   the opening chat's first prompt when there is one (a module store set by `useStartChat`, cleared when `Chat` mounts),
   skeletons otherwise (opening a chat from the sidebar).
3. **`useStartChat` opens the chat and warms it first.** Right after `POST /sessions` it calls
   `router.prefetch(href, { kind: "full" })`, so the page is fetched while the run is queued. Once the run is queued it
   starts fetching the chat's details, seeds its transcript with the prompt as typed at `seq` 0
   (`seedFirstPrompt`, marked stale so the saved copy replaces it on open), and pushes the route. Callers no longer push.
4. **`Chat` shows its messages once the transcript is in,** not once the chat's details are too; its model and approval
   pickers hold a skeleton's place until the details arrive.

## Alternatives considered

- **Only a fallback on the page.** Removes the blank, but the message still disappears for a skeleton and comes back.
- **Await the route prefetch before pushing.** `router.prefetch` returns nothing to wait on; the fallback covers a
  prefetch that hasn't landed.
- **`<ViewTransition>` between the home page and the chat.** A smoother morph, but the layouts now match, so there is
  little left to animate; worth revisiting with the box sliding from the middle to the bottom.

## Consequences

- The first prompt shows as typed (images from their data URLs, `@` mentions without chips) until the saved copy
  loads; a transcript whose `seq` 0 isn't the prompt is corrected on that refetch.
- The fallback's prompt is global: opening another chat before the new one mounts could show the new chat's prompt in
  that chat's fallback for a moment. `Chat` clears it on mount.
- Next keeps the home page mounted but hidden once the chat opens, so its send state would outlive the send: "New chat"
  came back to the message just sent, read-only (ADR-097's box had the same fault). `NewChat` resets it in an effect
  cleanup, which runs when the page is hidden.
- Playbooks starting in a new chat (ADR-057) get the prefetch and detail fetch too; they have no typed prompt to seed.
