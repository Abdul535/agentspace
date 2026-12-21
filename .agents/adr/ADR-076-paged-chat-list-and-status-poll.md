# ADR-076 — The chat list a page at a time, and a tiny status poll instead of the list

- **Status:** Accepted
- **Date:** 2026-12-22
- **Deciders:** project owner (scaling to-do #4; the defaults are recorded here)

## Context
ADR-021 §3 had the sidebar refetch `GET /sessions` every 2 s while any chat ran and every 10 s otherwise, in every open
tab in view. The answer was every chat the user had, unpaged, each a full `SessionPublic` with its system prompt and
tool lists, and each call read the user row, the list and the user's active runs. The cost grew with users × tabs ×
chats: the list was 66 KB at 100 chats and 331 KB at 500. Search (ADR-021 §2) filtered that list in the browser, which
stops working once the list comes a page at a time.

How the reference designs do it: opencode's `SessionStore.list` (`packages/core/src/session/store.ts:152`) pages by an
anchor of `(time_updated, id)`, newest first, and searches titles on the server. Session status reaches its clients as
events on its one SSE stream (ADR-021).

## Decision
**In one line:** the list comes a page at a time with only what a row shows, and the web polls a tiny status instead of
the list, fetching the list's first page again only when the status says the list changed.

1. **A slim list, a page at a time.** `GET /sessions?limit=&cursor=&search=` answers a JSON array of `SessionListItem`
   (`id`, `title`, `updated_at`, `branched_at`, `cursor`): no transcript, prompt, tools or run state. Most recently
   active first; archived and subagents' chats left out, as before. `limit` is 50 by default and at most 100. A page
   shorter than `limit` is the last.
2. **Keyset paging.** An item's `cursor` is opaque (base64url of its `updated_at` and id); the page after it holds the
   chats with `(updated_at, id) < (at, id)`, read from the partial index `sessions_listed (user_id, updated_at, id)
   WHERE archived_at IS NULL AND parent_session_id IS NULL`. Chats active at the same instant each come once, and a
   cursor still works after its chat is archived. A cursor that doesn't decode is a 422 ("reload the list"). Still an
   array, with a cursor on each item, so a tab running the old web app keeps working.
3. **Search on the server.** `search` (at most 200 characters) keeps the chats whose title as shown,
   `coalesce(title, 'Untitled chat')`, holds it in any case (`ILIKE`, with `%`, `_` and `\` taken literally). It walks
   the user's listed chats in order through the index. The web waits 250 ms after typing stops and keeps the last
   results on screen until the new ones arrive.
4. **A status to poll.** `GET /sessions/status` answers `running` and `awaiting_approval` (chat ids) and `list_version`.
   One statement: the user's active runs on listed chats (`array_agg`, and a `FILTER` for the waiting ones), the newest
   activity among listed chats with no active run, and the user's latest `archived_at` (partial index
   `sessions_archived (user_id, archived_at) WHERE archived_at IS NOT NULL`). `list_version` hashes those last two and
   the sorted running ids. It moves when a chat is made, named, archived or written to while no run holds it, and when
   a run starts or ends; a running chat's own messages leave it alone, or every poll during a run would fetch the list.
   The user id comes from the token alone, with no `users` read.
5. **Naming is activity.** `set_title` sets `updated_at`, so a name given after a quick run ended still moves the
   version and reaches other tabs.
6. **How the web polls.** `useSessionStatus` asks every 3 s while one of the user's chats runs or waits, every 30 s
   otherwise, and not while the tab is hidden. A run this tab starts or watches asks again at its first event and at
   its end, and so do making, branching, archiving and switching a chat, so the tab's own changes show at once.
7. **Refreshing without moving what's loaded.** When `list_version` moves, each loaded list fetches its first page
   again and puts it on top: the chats in it leave the pages below, a chat that ranks above its last one but isn't in
   it has left the list and goes too, and the pages below stay as they are, so nothing the user scrolled to moves. A
   search no longer on screen is dropped instead. If that fetch fails, the status keeps the old version, so the next
   poll tries again. Archiving drops the chat from every loaded list at once, then asks for the status.
8. **Loading more, and its states.** A row at the list's end loads the next page when it comes within 160 px of view,
   one page at a time. The rows are skeletons while the first page loads, then "No chats yet." or "No chat matches.",
   "Loading more chats…" at the end (a row's height, so nothing jumps), "Couldn't load more chats" with Retry after a
   failed page (not tried again by itself), and "No older chats" under a long list. The schedule form's chat field,
   a native select of every chat, becomes a searchable picker that loads the same way.

## Alternatives considered
- **Push: one event stream per user** ("chat X started, ended, needs approval"), with a slow poll as fallback. Instant
  and no polling, but one more long-lived connection per tab, and the worker would have to publish to a per-user
  Stream. The status poll is one small indexed query: 20 a minute per tab only while something runs, 2 otherwise. Worth
  it once more live state needs pushing (as ADR-021 said).
- **Only `GET /sessions/running`** (the to-do's smaller option). Says which chats run, but not that the list changed
  some other way (a chat made, named or archived in another tab), so the list would still need a poll of its own.
- **`ETag` and `304` on the list.** Saves the body when nothing changed, but still runs the list query on every poll,
  and still sends every chat when anything changed. `list_version` answers "did anything change?" in 86 bytes.
- **Offset paging (`?page=2`).** Chats move to the top as they're used, so offsets shift between requests and rows
  repeat or go missing. Keyset paging doesn't.
- **An `{items, next}` envelope.** Clearer, but every tab still running the old app expects an array and would break
  until reloaded; a cursor on each item keeps the array.
- **Refetching every loaded page when the list changes** (TanStack's own refetch of an infinite query). One request
  per loaded page per change, and page edges shift as chats move. One first page, merged, is one request.
- **A version counter column bumped on every change.** Exact, but every write path (messages, runs, names, archive)
  must remember to bump it. A version derived from the columns the list already orders by can't drift from it.

## Consequences
- **Measured** (`apps/api/loadtest`, one API server and one worker on this machine):
  - `steady`, 20 users for 60 s, each with 100 chats made beforehand (`--existing-chats 100`): before, 585 list
    requests of 66.2 KB (about 38.7 MB in the minute), p95 18 ms; after, 411 of 11.1 KB (about 4.6 MB), p95 14 ms,
    plus 411 status requests of 86 B, p95 16 ms. API CPU 38% at peak and 13% on average (before 41% and 15%); 179
    replies in both.
  - The first page is 11.4 KB at 100 chats and 11.5 KB at 500 (the whole list was 66 KB and 331 KB).
  - In the app, with 130 chats: while a chat ran or waited for approval, the sidebar sent one status request (105 to
    139 B) every 3 s and fetched the first page once, when the run ended (11.3 KB); idle, one status request (71 B)
    every 30 s.
- Another tab sees a chat start, end, move up or get its name within 3 s while something runs, within 30 s otherwise
  (ADR-021: 2 s and 10 s).
- Pages loaded below the first stay as they were loaded. A chat archived in another tab stays in this tab's lower
  pages until it reloads, and if more than 50 chats change between two polls, one may show at its old place there.
- Deploy the API before the web app. Old tabs get the first 50 chats and no spinners until they reload. A new web app
  on the old API gets every chat as one page, unsearched, and no spinners until the API is deployed.
- Search still matches titles only, now across all of the user's chats rather than those loaded. It reads the user's
  chats in order: a `pg_trgm` index if users reach tens of thousands of chats.
- `RunManager.running_sessions` is gone; `GET /sessions/{id}` keeps `running` and `awaiting_approval` for the chat's
  own page.
- Supersedes in part ADR-021 §2 (search in the browser) and §3 (polling the list), and ADR-007's `running` on
  `GET /sessions`.
