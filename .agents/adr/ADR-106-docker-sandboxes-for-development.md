# ADR-106 — Docker sandboxes for development, made like Daytona's

- **Status:** Accepted
- **Date:** 2026-12-28
- **Deciders:** project owner

## Context
Locally a chat runs in a folder on the developer's machine (`local`): their own Node, Python and memory, no limits and
no wall. What works there can fail on Daytona, as `next build` did in 1 GiB (ADR-104). Developing against Daytona
itself needs a key, costs money, and makes each command wait on the network. The owner asked for a local container with
Daytona's resources and packages.

## Decision
A third backend, `AGENTSPACE_WORKSPACE_BACKEND=docker`: one container per chat, on this machine, with no key. It is a
second real adapter behind the ports of ADR-035 (`Box`, `Terminal`, `Sandboxes`), in `workspace/docker.py`, so tools,
files, MCP servers, terminals and previews use it unchanged. `local` stays the default.

Compared with a real sandbox made the same day by the same probe script:

| | Daytona | Docker backend |
|---|---|---|
| Image, user, shell | `daytonaio/sandbox:0.11.0`, `daytona`, zsh | the same (one `SANDBOX_IMAGE`); equal apt, pip and npm lists |
| Memory, swap, CPU | 3 GiB (`AGENTSPACE_SANDBOX_MEMORY_GIB`), none, 1 | the same |
| Processes, open files, `/dev/shm` | 16384, 1048576, 64 MB | the same |
| Idle stop | 15 min without a call; files kept | the same |
| Disk | 3 GiB | **no limit**: Docker's usual storage can't set one per container |
| Network | Tiers 1–2: package sites, git hosts, model providers | **open**; any other `AGENTSPACE_SANDBOX_NETWORK` is refused at startup |
| Root's privileges | all capabilities | **Docker's default set**: the machine is the developer's own |

- **Through the `docker` command**, not an SDK: it already finds Docker Desktop, contexts and `DOCKER_HOST`, and
  streams a command's output. No new dependency.
- **The container's main process is ours** (`docker_guest.py`, run by the image's Python). It exits when nothing has
  called into the sandbox for the idle time, so sandboxes stop even with the API gone. It also passes previews on:
  one port, published on 127.0.0.1, serves `http://<port>-<container id>.localhost:<published>`, and reaches apps that
  listen on the container's loopback only, which publishing their ports could not.
- **The image is never pulled during a chat.** `pnpm dev:api` and `pnpm dev:worker` pull it first
  (`scripts/sandbox-image.sh`); a chat without it says which command to run.

## Alternatives considered
- **Self-hosting Daytona.** Closest to the real thing, but a whole platform to run for one developer.
- **A Dockerfile of our own with the same tools.** Smaller than 7.7 GB, but it would drift from Daytona's image, which
  is what this is for.
- **`--privileged`**, to match root's capabilities. It would let a command in a sandbox take over the machine.
- **Emulating the Tier 1–2 network.** Daytona's list isn't ours to copy, and it changes.

## Consequences
- A pass here doesn't prove the disk or the network: the real-Daytona tests (`DAYTONA_API_KEY`) stay the last check.
- **Every checkout that shares the dev database also shares its queue**, so a chat sent from one can be run by another
  checkout's server, with that server's backend. With `local` there, the command runs on the host. Use the same backend
  in every running checkout, or give the worktree its own database (`pnpm db:own`).
- A sandbox can reach the internet and the services this machine offers to Docker. It is for development, not for users.
- A terminal closes when the API restarts, since Docker can't attach to a running `exec` again.
- Containers stay until deleted, as Daytona's do. README has the command.
- CI skips the tests that need the image; the idle timer and the preview relay are tested without it.
