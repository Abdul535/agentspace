# ADR-077 — A chat's transcript a page at a time, read only where needed, with its images stored apart

- **Status:** Accepted; §5 superseded in part by ADR-086 (with a bucket set, an image's bytes are an object in it and its row keeps the key)
- **Date:** 2026-12-22
- **Deciders:** project owner (scaling to-do #5; the defaults are recorded here)

## Context
Opening a chat sent its whole transcript twice: `GET /sessions/{id}` parsed every message row into models and
serialized it again, and so did the `run_snapshot` that `GET /sessions/{id}/events` starts with (ADR-028, ADR-075).
Pasted pictures sat in the message JSON as base64 (ADR-015), so each one rode along on every open, snapshot and run.
Queueing a prompt read the whole transcript to check the run could start, and the run read it all again to build the
model's context, even when compaction (ADR-009) leaves the model only its end.

Measured before this change (f575f14), on a 5,000-message chat with 20 pictures of about 250 KB: `GET /sessions/{id}`
answered 12.4 MB in 154 ms (p50), the snapshot the same 12.4 MB in 134 ms, and each open cost the API about 220 ms of
CPU. At 500 messages it was 1.2 MB and 27 ms: the cost grew with the chat. ADR-015 left "a file store with references
instead of inline base64" for when size hurts.

## Decision
1. **The transcript comes a page at a time.** `GET /sessions/{id}/messages?before=<seq>&limit=<n>` returns
   `[{seq, message}]`, newest first: 50 by default, 100 at most. `seq` is the message's place in the transcript,
   counted from 0 without gaps; `before` is the oldest `seq` of the page before, and a short page means the start was
   reached. `GET /sessions/{id}` no longer carries `messages`; it carries `length`, `usage` (cost and tokens summed in
   SQL, a branch's copied part apart), `can_continue`, and `anchors`: the few messages the page reads wherever they
   are (the latest to-do list and the latest accepted one, the playbook's current step and its first).
2. **The web opens on the newest page and loads older ones as the reader scrolls up.** The top of the chat shows
   "Loading earlier messages…" while there are more, "Couldn't load earlier messages" with Retry after a failure (not
   tried again by itself), and "Start of this chat" at the start. Whatever is added above, the message at the top of
   the loaded part stays where it was on screen: `useStickToBottom` measures it before paint, and the scroller has
   `overflow-anchor: none` so the browser's own anchoring doesn't add a second shift. "Jump to latest" and following
   new output work as before. The context and activity panels say they cover the newest N of M messages, with
   "Load earlier".
3. **The live stream sends only what the browser lacks.** `GET .../events?after=<seq>` starts with a snapshot whose
   `start` is the place of its first message and whose messages are those after `after`; with no `after`, or one more
   than 200 messages behind, only the newest 50, and the browser pages in the rest. `message_end` carries the
   message's `seq`. Resuming with `Last-Event-ID` is unchanged (ADR-028): no snapshot at all. When a run ends, the web
   fetches the newest pages back to what it has (four at most; further behind, it starts again from the newest page).
4. **Each reader reads only its part.** Queueing a run reads the transcript's last rows (`length`, `can_continue`). A
   run reads from where the model's context starts (the first message the latest compaction summary keeps) and the
   few older messages it still uses (`RunHistory.earlier`: tools `tool_search` loaded, prompts that mention an agent,
   the first step of the playbook it follows). Work over a whole chat (export, eval grading) reads 500 rows at a
   time. Partial indexes on `messages` find the latest summary, playbook step and tool result without a scan. The
   single-column index on `messages.session_id` is dropped: the unique `(session_id, seq)` index serves every lookup
   by chat, and with both, stale statistics after a bulk insert led Postgres to sort a whole chat to answer one page.
5. **Images live in their own table.** `images` holds each image's bytes with its owner, chat, type and size. Saving a
   message stores its inline images there in the same transaction and leaves `{"type": "image", "id": ..., "data":
   "", "mime_type": ...}` in the message. `GET /images/{id}` serves the bytes to their owner only (404 for anyone
   else's or a missing one, ADR-025), typed as saved, with a sandbox CSP and `nosniff`. A run turns ids back into
   base64 only when it builds a model request; an image whose copy is gone becomes a short text note. A prompt resent
   by "Edit and resend" or a branch passes the id, not the bytes. Every caller goes through `session/images.py`, so
   moving the bytes to object storage (scaling to-do #12) changes that module only.
6. **Older messages are read as they are, not migrated.** A block with `data` and no `id` is an inline image
   (ADR-015) and works everywhere it did. Moving them would rewrite every message row that holds a picture: a long,
   write-heavy migration over the live table, for nothing a user sees. The two shapes meet in one place, and old
   chats get opened less and less.
7. **Read-only transcript responses pass the stored JSON through.** The page route joins the rows' `data::text` into
   the response instead of parsing it into models and serializing it again; it was checked when it was saved. For a
   50-message page that is 0.03 ms of CPU instead of 0.37 ms with a picture in it, 0.01 ms instead of 0.22 ms without.

## Alternatives considered
- **Pages by offset** — simpler to ask for, but a message saved while the reader scrolls shifts every page after it.
  `seq` cursors don't move.
- **Render only the rows on screen (virtualization)** — keeps the page light even after scrolling through thousands of
  messages, but variable heights, anchoring and the browser's find-in-page get much harder. Paging already bounds what
  loads unless the reader scrolls through all of it.
- **Keep images inline and leave them out of responses** — the pages get small, but runs still carry every picture
  and the rows stay large.
- **Object storage now** — that is to-do #12; the module boundary keeps it a swap.
- **`Cache-Control: no-store`, as outputs have (ADR-056)** — outputs avoid the browser's HTTP cache because it is keyed
  by URL, not by who is signed in, and a deleted output would keep loading. A stored image never changes, its id can't
  be guessed, `Vary: Authorization` keeps one user's copy from another, and a long chat shows the same pictures on
  every visit. So images get `private, max-age=31536000, immutable`: a revisit loads them from the disk cache.

## Consequences
- After, on the same 5,000-message chat: `GET /sessions/{id}` is 937 B in 17 ms; the newest page 393 KB in 8 ms (one
  older inline picture of 250 KB is in it); the stream's first event 165 B in 4 ms. The API spends about 11 ms of CPU
  per open at 500 messages and at 5,000. The load test's `long-chat` scenario measures it.
- Rows go out as they were saved. A field added to a message model later is missing from older rows: the web treats
  such fields as optional (as it already did for `retried`, `details`, `error_message`, `is_error`), and a field it
  must have needs a backfill migration.
- A branch's copied messages share the source chat's stored images by id. Chats are archived, never deleted (deleting
  a half-made branch removes only images it saved itself), so this holds; a future hard delete of chats must keep the
  images a branch still uses.
- Order of deploys: the new web works with the old API (no page route: it reads the detail's `messages`), so the web
  goes first. A tab still running the old web shows an empty chat once the new API is out, until it reloads. Rolling
  back past this revision is `alembic downgrade 3a5c75e85aeb`, run with this code as any rollback past a migration
  must be: it writes every stored image back into its messages (one whose copy is gone becomes a short note) before it
  drops the table, so the code before reads every chat as it did.
- A tool's image (a screenshot from `read`) still reaches the browser once as base64 in the live `message_end` event
  and in a snapshot while its run goes on; it is stored apart when saved, like a pasted one.
- Panels that read the transcript (files, activity, context) cover the loaded part and say so; the cost in the header
  is the server's total for the whole chat.
- ADR-015's "Not built: a file store with references" is built here, in the database behind a module; the rest of
  ADR-015 stands. ADR-028's snapshot now sends only what the browser lacks.
