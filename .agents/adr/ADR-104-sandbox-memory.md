# ADR-104 — A sandbox gets 3 GB of memory

- **Status:** Accepted; replaces ADR-035's use of Daytona's default snapshot
- **Date:** 2026-12-28
- **Deciders:** project owner

## Context
We never chose a sandbox size, so each got Daytona's default: 1 vCPU, 1 GiB of RAM, 3 GiB of disk. On staging, an agent
that had finished its code change lost five minutes to a Next.js dev server and a `next build` that the kernel kept
killing, until its run was stopped with no answer.

Measured on real sandboxes, with this repo's web app (`memory.max` and `memory.events` in the sandbox's cgroup):

| RAM | `pnpm install` | dev server + Chromium screenshots | `next build` |
|---|---|---|---|
| 1 GiB | killed | didn't finish | never got that far |
| 3 GiB | works | works, no kills | works, no kills |

The account limits are the other side (ADR-072: it is the user's own account). Tier 1 has 10 GiB of RAM for all running
sandboxes and 30 GiB of disk, and a stopped sandbox keeps its disk until it is archived a day later.

## Decision
New sandboxes get `AGENTSPACE_SANDBOX_MEMORY_GIB`, 3 by default, and keep 1 vCPU and 3 GiB of disk.

- **3, not 4:** `max_runs_per_user` is 3, and three sandboxes of 3 GiB fit Tier 1's 10 GiB. Of 4 GiB, only two do.
- **Made from an image**, `daytonaio/sandbox:0.11.0`, the one behind the default snapshot: only a create from an image
  takes a size. Daytona builds it once per account (5 s the first time we saw, then about 1 s).
- **So a build can be under way or fail.** A second prompt waits for a build; a sandbox whose build failed never ran and
  holds no files, so it is deleted and made again rather than blocking its chat for good.
- **A full account says so:** which limit, that idle sandboxes stop by themselves, and where to raise it.

## Alternatives considered
- **The `daytona-medium` snapshot** (2 vCPU, 4 GiB, 8 GiB disk). One line, but at 8 GiB of disk a Tier 1 account holds
  three stopped chats instead of ten.
- **Resizing existing sandboxes.** Daytona's API answered 404 to the SDK's `resize`.
- **Falling back to 1 GiB when the account is full.** The chat would start and then fail the way this ADR fixes.

## Consequences
- An awake sandbox costs about $0.099 an hour instead of $0.067, on the user's account, at Daytona's list prices.
- A Tier 1 account runs three sandboxes at once instead of ten; one stays awake for 15 minutes after its last use.
- Chats that already have a sandbox keep 1 GiB. A new chat gets the new size.
- The image is pinned: a newer one is a change to `SANDBOX_IMAGE`, checked by the real-Daytona test.
- Bigger projects can still run out. The agent isn't told when a command was killed for memory; that is separate work.
