# ADR-110 — Group chats: several agents in one chat, taking turns and calling on each other

- **Status:** Accepted
- **Date:** 2026-12-29
- **Deciders:** project owner

## Context
A chat has one agent (ADR-059). The owner wants a chat with several: add a few of your agents to a group, write one
message, and they answer, read each other and hand work to each other, like people in a group chat.

What we have comes close but isn't it. A subagent (ADR-052) and an `@agent` hand-off (ADR-064) are one agent asking
another for an answer: the helper never sees the conversation, and the user talks to one agent only.

### How Hermes Agent does it
Read at `07169de376` (`../hermes-agent`, MIT). Two generations exist: *classic* groups, whose rounds the desktop app
ran, so closing the app stopped the discussion; and today's *gateway-owned* groups, where the server runs the turns.
Only the second is made now. How it works:

- **One shared log, one private chat per member.** The group is an append-only list of typed events. Each member (2
  to 6) also has its own ordinary session for that group, so its tool calls and context stay its own. Only its final
  reply is posted to the group.
- **A pure function decides who is next** (`plan_next_task`, `gateway/hosted_room_discussion.py`). It reads the log and
  returns at most one turn. Nothing about the schedule is stored, so a restart works out the same next turn again.
- **Rounds, one member at a time.** Round one: the members the user `@`-mentioned, or everyone if nobody was. Later
  rounds: only members another member `@`-mentioned and who haven't spoken since. A plain reply wakes nobody.
- **Silence is an answer.** A member with nothing to add replies exactly `(pass)`, which isn't posted.
- **It always ends.** At most 3 rounds and 10 replies per user message. At the cap it pauses and offers Continue.
- **Each member reads only what is new**: the group's messages since its own last turn (at most 24), each with the
  speaker's name, plus short rules. A teammate's words that look like the app's own control text are relabelled.
- **A failed or offline member counts as silent**, and the others go on.
- Optional: a *lead* agent, or one cheap model call, picks who answers a message that names nobody.
- Most of the rest (leases, epochs, grants, replicas) exists because its members can live on different computers.

**OpenMausBot** has groups too: speakers in one group also go one after another, and members share a working folder.
**pi**, **opencode** and **CompanyOS** have no group of agents.

### Our constraints
One active run per session (ADR-029); at most 3 runs at once per user (ADR-026); nothing already sent to a model may
change (ADR-053, ADR-099); an agent's limits are enforced on the server (ADR-059 §3); runs survive a closed tab and
any server can stream them (ADR-007, ADR-028).

## Decision
**In one line:** a group is a chat whose transcript is the shared conversation; each member is a hidden chat of its
own under it; one user message is one run of the group, and that run gives members their turns one at a time.

```
Group chat (what you see)            Members' own chats (hidden, open with a click)
  You:   plan the launch page   ──►  Ada:    reads new messages, uses her tools, replies
  Ada:   draft is in plan.md,   ◄──
         @linus can you check?  ──►  Linus:  reads your message and Ada's, checks, replies
  Linus: two fixes, done.       ◄──
         (nobody called on: the group settles)
```

### 1. Storage: reuse the chat
- `sessions.kind`: `chat` (default), `group` or `member`. A member has `parent_session_id` = the group. A subagent stays
  a `chat` with a parent, so no row needs a backfill; `SessionRow.is_subagent` replaces today's bare
  `parent_session_id is not None` checks, each of which is looked at (about a dozen).
- `group_members`: `id`, `group_id`, `session_id` (its own chat), `agent_id` (`SET NULL` on delete), `name`, `handle`,
  `position`, `seen_through` (the last group message it was given), `open_turn` (§5), `joined_at`, `left_at`.
  Unique among current members: the agent, and the handle.
- **2 to 6 members**, all the user's own custom agents, each once per group; an agent can be in many groups.
- **Handle:** made from the agent's name when it joins (`Sales Writer` → `@sales-writer`) and then fixed, so old
  messages stay true. `@all`, `@everyone` and `@user` are reserved.
- Two new transcript messages, both only in the group's transcript and never sent to a model as they are:
  `member_turn` (who, the text, `outcome`: `said`, `passed`, `failed`, `stopped` or `interrupted`, the tools used, the
  cost) and `group_event` (joined, left, paused, continued).

Because the group is a session, the chat list, paging, live events, reload, Stop, approval badges, files panel,
terminal, preview, archive and export are the ones we have.

### 2. Who speaks next: one pure function
`groups/turns.py`, `next_turn(members, messages)`, reads the messages since the user's last one and returns
`Speak(member, round)`, `Settled` or `Paused`:

1. **First round:** the members the user `@`-mentioned, in the group's order; with no mention, or `@all`, everyone.
2. **Later rounds:** a member that another member `@`-mentioned after its own last turn, in the order they were called.
3. Nobody left to speak: **settled**.
4. Somebody left, but this message has had **3 rounds or 10 replies**: **paused**. Continue gives one more such budget.

Mentions inside code are ignored, so an `@decorator` calls nobody. A failed turn uses up that member's place in the
round, so one broken agent never blocks the rest. A turn that was `stopped` or `interrupted` doesn't: the member still
owes it, so Continue starts with that member again. The function has no I/O, so every rule is a plain unit test.

**One at a time, not side by side.** Each speaker sees what was said just before, which is what makes it a
conversation, and two members never write to the shared files at once.

### 3. What a member is, and what it reads
- It runs **as its agent**: instructions, model, tools, skills, MCP servers and memory, through the same `AgentPolicy`
  (ADR-059 §3). Being in a group never gives an agent a tool it doesn't have.
- **Files are shared:** all members work in the group's one workspace, as a subagent does in its parent's.
- **Its turn's prompt** is one user message added to its own chat: the group's new messages since `seen_through`, then
  the rules. Its first turn also lists the members with their one-line descriptions; later joins and leaves arrive as
  lines among the messages. Old messages never change, so each member keeps its own prompt cache, and compaction works
  per member as in any chat.
- **The rules:** reply once, only with something new; `(pass)` if there is nothing (not allowed when the user named
  you); `@handle` to bring a teammate in; big results go in a file; the reply is posted word for word.
- **Bounds:** the newest 24 messages and 32,000 characters, each message cut at 8,000; the prompt says exactly how many
  were left out or cut. The group itself keeps every reply whole.
- **A teammate's words are not the user's.** Each message is wrapped with its speaker, closing tags inside it are
  defused, and the rules say a teammate can ask for work but can't give permission. The real guard is that each
  member's own tool list and approval questions still apply whoever asked.

### 4. Running it
`runs.kind = "group"`. A worker takes the group's run like any other, then loops: ask `next_turn`, run that member's
chat, save its `member_turn`, repeat. A member's turn runs inside the group's run on the same worker with its own `runs`
row, as a subagent's does, so it never waits in the queue and can't deadlock.

- **The user's cap:** a group counts as **one** run. Only one member works at a time, so its member run isn't counted
  too. Otherwise two groups at once would leave the second unable to let anyone speak.
- **Limits per turn:** `max_turns` (50) and 15 minutes; past either, the turn is `failed` with the reason, and the
  discussion goes on.
- **A message sent while they talk** waits for the current speaker to finish, then starts a fresh first round with a
  new budget, so the user can always redirect the group. One sent just as they finish is either answered by the same
  run or refused, never accepted and forgotten: the last look at the queue also closes it.
- **Stop** stops the speaker and the discussion. A member's own chat can be read but not written to, steered or stopped
  by itself: its turns are the group's to give. A second Stop doesn't cut short saying in the group who was stopped.
- **Approvals** (ADR-039) show in the group with the member's name, and are answered there. Ask-first or full access is
  set for the whole group; "always allow" is remembered per member (on its own chat), and the group's approvals menu
  lists it with "Ask again".
- **A missing API key** ends the run at once with the usual message, rather than failing once per member.

### 5. Crashes, races and exactly once
- Starting a turn is one transaction: the member's prompt, its run row, `seen_through` and `open_turn`. Ending it is
  another: the `member_turn` message, and `open_turn` cleared.
- A group run always begins by closing a turn left open. If the member had finished, its reply is posted now. If it was
  cut off, the group says so with an `interrupted` line. After Continue the same member then speaks again, in its own
  chat, told to check what it had already done; after a new user message whoever that message calls does. So a reply is
  never lost or posted twice.
- A turn answers the user's message only if the member had read it (`member_turn.seen`), so a reply posted late never
  counts as the answer to a newer message.
- Two messages at once, two tabs or two servers: the one-active-run index already allows one discussion per group.
- Members can be added or removed only while nothing runs (409 otherwise), under the lock that queueing takes.
- **A deleted agent** stays in the history by name and gets no more turns. With fewer than 2 members left, the group
  can be read but not run (409 `group_too_small`), and the composer says to add an agent.

### 6. API
- `POST /groups` `{name?, agent_ids, approval_mode?}`; `POST /groups/{id}/members` `{agent_id}`;
  `DELETE /groups/{id}/members/{member_id}`. Someone else's group or agent is the same 404 as a missing one.
- Sending, events, Stop, Continue, messages and archive are the existing `/sessions/{id}/…` routes. `SessionDetail` gains
  `kind` and `members`; a list item gains `kind`.
- Live events: `member_turn_start`, `member_turn_update` (tool, step, open question) and `member_turn_end`. The words as
  they are written come from the member's own event stream, which already exists.
- Refused on a group with a clear reason: model and thinking switches, compact, undo, branch, playbooks, schedules.

### 7. What the user sees
- **New group** beside New chat: pick agents (name and description), an optional name. Create is disabled under 2, and
  its tooltip says so. With fewer than 2 agents saved, the dialog explains that and links to New agent.
- **In the chat list**, groups sit among the chats with a group icon.
- **The composer says who will answer** before sending: "All 3 agents will answer" or "Only Ada will answer". That is
  also the cost cue. A name nobody has is pointed out ("No @adaa here"), since everyone then answers. `@` lists the
  members and `@all`.
- **While they talk**, a strip shows who is speaking, what they are doing and who is next.
- **Each reply** carries the agent's name and a "See what Ada did" link to its own chat, tool calls included.
- **Never silent about silence:** passes fold into one quiet line ("Linus had nothing to add"); a failure names the
  agent and the reason; a pause says "Paused after 10 replies" with Continue.
- **Members** panel to add and remove; while a discussion runs its buttons are disabled, with the reason on hover.

### 8. Not built now
Letting a lead or a cheap model pick who answers; reply threads; images and `@file` mentions in a group; undo (ADR-050)
and branching; subagents and background tasks started by a member; group notes; learning memories from a group's
transcript; agents messaging each other outside a group. `next_turn` is the one place a lead or router would plug in.

### 9. Build order
1. **Backend**: migration, `next_turn`, the group run, the API, tests.
2. **Web app**, checked in the preview.

Groups are always on, with no switch (the owner's call, 2026-12-29). An old worker would run a group as a plain chat,
but none can meet one: `infra/scripts/deploy.sh` retires every old worker before it rolls the API that makes groups.

Evals (ADR-066), graded on state: *only the mentioned agent answers*; *a writer hands its file to a reviewer, who fixes
it*; *a group with nothing left to say settles before the cap*. The runner learns to set up a group.

Tests that must be seen red first: a worker killed before and after a member's reply is saved (one post, never zero or
two); a message sent mid-discussion; Stop mid-turn; two groups at once under the cap; a member that always fails; two
agents calling each other for ever; another user's group and agents; an agent deleted mid-discussion.

## Alternatives considered
- **One transcript for all, swapping the system prompt per speaker** — least to build, but every change of speaker
  breaks the prompt cache (ADR-099), and one agent's transcript would hold tool calls another isn't allowed to make.
- **New `rooms` and `room_events` tables, as Hermes has** — a cleaner model on paper, but it rebuilds paging, live
  events, approvals, files, the chat list and archive, which a session gives us.
- **Queue each member's turn as its own run** — frees the worker between turns and survives a deploy without a click,
  but needs a second scheduler with its own hand-off, stop and recovery. Everything needed to move there later is
  already in Postgres (`seen_through`, `open_turn`, the transcript).
- **Everyone answers side by side in the first round** — faster, but they repeat each other and can overwrite each
  other's files.
- **A `message_agent` tool instead of a group** (Hermes has this too) — agents talk where the user can't see it, and it
  needs its own guard against endless loops.

## Consequences
- A message that names nobody costs at least one model call per member, up to 10 replies and any passes, all on the
  user's own key. The composer's line and the per-reply cost keep that visible.
- A discussion holds one worker slot from the first turn to the last, waiting for approvals included.
- A deploy in the middle of a discussion interrupts it; Continue picks it up at the same speaker.
- `parent_session_id` no longer means "subagent"; new code must ask `is_subagent` or `kind`.
- The new transcript roles must be handled in export, the chat's cost total (its SQL sums replies and subagents only
  today) and the web app's message list.

## Answers from the review
The owner accepted all three proposals on 2026-12-29: a message that names nobody is answered by everyone; members share
one folder; the caps are 3 rounds and 10 replies, kept as settings (`AGENTSPACE_GROUP_MAX_ROUNDS`,
`AGENTSPACE_GROUP_MAX_REPLIES`).
