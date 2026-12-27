# ADR-097 — A chat is made by its first message, not by "New chat"

- **Status:** Accepted
- **Date:** 2026-12-27
- **Deciders:** Project owner

## Context

"New chat" called `POST /sessions` at once and opened the empty chat. Every click left a chat behind, so the sidebar
filled with "Untitled chat" rows nobody wrote in. Opening one was also slow: the button waited for the create, then
for the sidebar's status and list refetch (the mutation's `onSuccess` returned that promise), then the chat page
fetched the chat, its previews (a Daytona lookup for a sandbox a new chat can't have yet), skills and agents.

## Decision

1. **"New chat" opens a draft, and the draft saves nothing.** It's a link to `/`: the home page shows a message box in
   the middle ("What can we work on today?") with the agent, model, thinking and approval pickers. Picks are kept in the
   page's memory. `/?agent=<id>` opens it with that agent picked (the agents page's "New chat").
2. **Sending the first message makes the chat.** `useStartChat` calls `POST /sessions` with the draft's settings, then
   sends the message, waits for its first event (the run is queued), and opens `/sessions/{id}`, which attaches to the
   run. It's the flow playbooks already used to start in a new chat (ADR-057), now shared by both.
3. **A refusal leaves no chat behind.** If the server refuses the first message (an error status or a rate limit),
   nothing ran, so the chat is archived and the message goes back into the box with the reason shown. A dropped
   connection leaves the chat alone: the run may have started.
4. **`POST /sessions` takes `approval_mode`,** so a chat starts with what the draft picked. Before, a pick meant a
   `PATCH`, which also wrote a "Switched approvals" notice ahead of the first message.
5. **The pickers take a `SettingsEditor`** (`components/chat/settings-editor.ts`): a chat's PATCHes the session; the
   draft's sets local state. The pickers don't know which they have.
6. **`@` mentions in a draft offer skills and agents, not files** (`MentionRules.sessionId` is null): no chat means no
   workspace. Skills now load only when the `@` menu opens.

## Alternatives considered

- **Create on click, delete if unused.** Keeps the old flow, but needs cleanup on leave, tab close and crash, and two
  tabs race. A draft that saves nothing has nothing to clean up.
- **One endpoint that creates the chat and queues the first message together.** Atomic, so no archive on refusal. But
  it duplicates the message route's checks (mentions, images, keys, budgets) or moves them. Reusing the playbook flow
  meant no new API surface. Revisit if refusals turn out to be common.
- **Keep the empty chat page and defer only the `POST`.** The chat page reads everything from a session id, so every
  panel would need a "no session yet" state. The home page is a smaller surface.

## Consequences

- The sidebar lists only chats that hold a message. Chats left empty by the old flow still open and work as before,
  including their own agent picker.
- Sending the first message waits for the create plus the server queueing the run before the chat opens. The box keeps
  the message, read-only, with Send spinning, so the wait is visible.
- `seedEmptyChat` and `useCreateSession({ opensEmpty })` are gone: no caller opens an empty chat any more.
- A refused first message leaves an archived chat in the database: hidden, but stored.
