# ADR-036 — MCP servers run inside the session's sandbox; remote ones are called from our server

- **Status:** Accepted
- **Date:** 2026-12-01
- **Deciders:** project owner

## Context
ADR-022 step 60, the last step of Milestone C. A stdio MCP server (ADR-017) is a
command we start, so today it runs on our API server, next to our secrets and
every user's data. That's why `AGENTSPACE_ENABLE_MCP` is `false` in production
(ADR-030). ADR-025 kept the MCP admin token for the same reason. Since step 28
(ADR-035), each session has its own Daytona sandbox where `bash` already runs.
MCP servers should run there too.

The hard part is the pipe. Every tool so far is one request and one answer
through Daytona's API, plus a one-way log stream for `bash` output. A stdio MCP
server needs a connection that goes **both ways** and **stays open**:
newline-delimited JSON-RPC on stdin and stdout for as long as the session uses it.

**The agent loop stays on our server** (ADR-004: "Secrets, the database and the
agent loop stay on the server"). The owner restated this for this step, so
nothing here may move decisions or model calls into the sandbox.

**The owner's prediction** (`.agents/learning-progress.md`, 2026-12-01) was
"Idea B": our own small program inside every sandbox, with one lasting
connection from our server, which starts the user's MCP servers there.

**How the references do it:**
- **opencode** starts stdio MCP servers through the workspace's own process
  spawner, the same one that runs shell commands, "so a workspace-backed
  location runs its MCP servers wherever the rest of its execution happens"
  (`packages/core/src/mcp/stdio.ts`). The spawner keeps stdin open for the
  whole session. Its open-source code has no remote driver, so it doesn't show
  how that pipe crosses a network.
- **CompanyOS** puts its own program, `kortixd`, in every sandbox. It runs the
  *whole agent loop (pi)* there and serves HTTP and SSE on port 8000 behind
  `KORTIX_TOKEN`. Connectors, remote MCP included, are called by the cloud API,
  so secrets never enter the sandbox. Its learnings show the cost of a program
  baked into every sandbox: "A deployed API is not a deployed daemon"
  (sandboxes ran the old `kortixd` until the snapshot was rebuilt), and a
  one-letter typo in the command that starts its MCP server kept the server
  from starting for six days while tests stayed green.
- **OpenMausBot** runs the engine, its shell and its MCP servers in one box.
  A remote MCP server's token never enters the box: the engine gets
  `http://127.0.0.1:18080/b/<token>/mcp-<name>` with no headers, and a broker
  outside the box adds `Authorization` (`server/bot-box/broker-mcp.ts`).
- **pi** is local-only. Its security docs say to run all of pi in a container
  if you want isolation.

**The spike** (`apps/api/scripts/spike_daytona_mcp.py`, results in
`.agents/research/step-60-mcp-pipe-spike.md`) tried three Daytona pipes against
a small MCP server in a real sandbox:

| | Terminal, cooked | Terminal, raw | Session command + input |
|---|---|---|---|
| 4 KB and 10 KB lines | lost (cut at 4,095 bytes) | intact | our own input echoed back as output |
| UTF-8, secret in env | ok | ok | ok |
| Round trip | ~0.25 s | ~0.28 s | ~0.27 s |
| stderr apart | no | no | yes |

It also found that an open connection doesn't keep a sandbox awake (stopped at
150 s idle with `auto_stop_interval=1`). A stop kills every server, and a dead
terminal can't be reconnected by id.

## Decision
**In one line:** with the `daytona` backend, a stdio MCP server is started
inside the session's sandbox through Daytona's terminal in raw mode, and
talked to by our existing client on our server. A remote (HTTP) MCP server is
called straight from our server and is never reachable from the sandbox.

### 1. Starting a process goes through the `Workspace` (as opencode does)
- `Workspace` gets one new method, `spawn(command, args, *, env)`, which returns
  a `Process` with the server's stdin, its stdout as lines, `wait()` and
  `kill()`. The working folder is always the workspace root, as for `bash`.
- **`LocalWorkspace.spawn`** is today's `StdioClient` start: a child process in
  its own process group, with the env allow-list from ADR-017.
- **`SandboxWorkspace.spawn`** goes through a new `Box` method, `terminal(...)`,
  which `DaytonaBox` implements with `create_pty_session`:
  - The `env` values travel as the terminal's env (a WebSocket subprotocol), never
    in the URL or the command line.
  - The first input is
    `stty raw -echo; printf '<nonce>\n'; exec <command> 2>>~/.agentspace/mcp/<server_id>.log`.
    Everything before the nonce line (the prompt, the typed command) is
    dropped. After it, stdout carries only the server's JSON. Its stderr goes
    to that log file, which is read back to explain a failed start.
  - `kill()` kills the terminal session, which takes the server with it.
- `StdioClient` becomes the protocol only (handshake, requests by id, ping,
  cancel) on top of a `Process`. The JSON-RPC code doesn't change.
- `McpManager.tools_for` takes the run's `Workspace` instead of a `Path`.
  Connections stay per session (ADR-017). A session's sandbox is opened, or
  woken, by the first MCP connect, as by the first tool call (ADR-035), and the
  `workspace_status` events cover the wait.

### 2. Sleep, death and calls in flight
- **Keep awake only while a call is in flight**, the rule `bash` follows: while
  an MCP call waits, the sandbox is pinged (`refresh_activity`) every 5 minutes.
  An idle connection doesn't hold the sandbox awake. ADR-017's 10-minute idle
  close comes before Daytona's 15-minute auto-stop anyway.
- **A closed terminal means "server gone".** It's the same as a crashed local
  process today: the connection is marked dead, and the next call or run starts
  the server again and does a new handshake (ADR-017's reconnect).
- **A call cut off by a stop or a crash is a tool error** that says the
  session's computer stopped and the server will restart on the next call. It
  is never retried, because the server may have already acted (ADR-017).

### 3. Remote (HTTP) servers are called from our server
- ADR-017 stage 2 (streamable HTTP) is built as part of this step, on our server
  and not in the sandbox. Its URL and headers (bearer tokens) are stored
  encrypted (`agentspace/encryption.py`, ADR-025), and the sandbox never sees them.
- **Requests to private addresses are refused.** Users give us URLs and our
  server fetches them, so before each connect the host is resolved, and
  loopback, private, link-local (`169.254.0.0/16`, the cloud metadata address)
  and unique-local addresses are refused, redirects included. Otherwise a saved
  "MCP server" could reach our VPC.

### 4. Turning it on
- **`AGENTSPACE_ENABLE_MCP` applies only to the `local` backend,** as
  `AGENTSPACE_ENABLE_BASH` does (ADR-035). With `daytona`, MCP is on: stdio
  servers run in the user's own sandbox, and HTTP servers pass the address check.
- **The MCP admin token applies only to the `local` backend.** With `daytona`,
  adding a stdio server is no more dangerous than the `bash` tool the same user
  already has, so ownership (ADR-025) is the only check.
- **Testing a server from the settings page** starts it in a per-user test
  sandbox, `agentspace-<env>-mcptest-<user_id>`. It's get-or-create by name like
  a session's (ADR-035), with the same idle stop, and nothing is created until
  the first test. The page shows "Starting a test computer…" during the wait.
  An HTTP server is tested from our server.

### 5. Built in two changes
1. **Stdio in the sandbox:** sections 1, 2 and 4, plus the settings-page states
   for "starting", "connected: N tools" and a failed start with the log tail.
2. **Remote HTTP servers:** section 3, plus "Connect to a URL" on the settings
   page.

After both, `AGENTSPACE_ENABLE_MCP` comes out of the production checklist
(ADR-030), and Milestone C is done.

## Alternatives considered
- **The whole agent loop in the sandbox (CompanyOS's `kortixd`).** MCP becomes
  local and easy. But the provider key, the loop's decisions and the user's
  data would sit next to code the model writes. Rejected by ADR-004 and by the
  owner again for this step.
- **Our own MCP program in every sandbox (Idea B, the owner's prediction).**
  One connection per session, clean pipes and less dependence on Daytona. But
  it's a program to build, bake into the image and keep in step with the API
  (CompanyOS's "a deployed API is not a deployed daemon"), and its port must be
  guarded by our own token. The spike showed the raw terminal is clean enough,
  so this isn't needed now. It stays the fallback if the terminal proves
  unreliable under load, or if we move to a provider without a terminal API.
- **The terminal in cooked mode.** It loses any line over 4,095 bytes (spike).
- **A session command with `send_session_command_input`.** Its input comes back
  on stdout (spike), where it can't be told apart from a request the server
  sends us.
- **Remote MCP from inside the sandbox.** One code path for both kinds, but the
  tokens would have to enter the sandbox, where the model's code can read them.
  CompanyOS and OpenMausBot both keep them out.
- **Keeping the sandbox awake while any server is connected.** It saves
  restarting servers between runs, but a session left open would never stop,
  and we'd pay for an idle sandbox.

## Consequences
- MCP can be on in production. Stdio servers can only touch their own
  session's sandbox, and remote servers' tokens stay on our server.
- A stdio server's secrets are inside the user's own sandbox. The server reads
  them from its environment, so the model's `bash` could read them too. The
  settings page says so next to the env fields. Only remote servers keep a
  token out of the model's reach.
- Every message to a sandboxed server takes about 0.3 s more than a local one,
  and a server restarts after each sandbox stop (seconds for `npx` startups).
  Tool calls are seconds anyway, so this is acceptable.
- `Workspace` grows from six methods to seven, and `Box` from five to six. A
  future provider must offer a two-way terminal or process stream, or the Idea
  B fallback.
- A test sandbox per user who tests a server adds a little Daytona cost. It
  stops after 15 idle minutes like any other.
- What the spike didn't test: many servers or sessions at once, and real npm
  servers (the spike blocked the network). The first change tests
  `@modelcontextprotocol/server-filesystem` in a real sandbox before it lands.

## Build notes (change 1, 2026-12-02)
Where the first change differs from, or adds to, the decision above:
- **`Process` has six members, not four:** `lines()`, `write()`, `wait()`, `kill()`, plus `stderr_tail()` (the
  log tail that explains a failed start) and `keep_awake()` (a context manager each request runs inside; a
  no-op on this server). `wait()` returns `None` when the connection was lost with no exit code: that is how
  a stopped sandbox is told apart from a crash. `spawn` also takes a `name` (the server id), which names the
  log file.
- **`Box.terminal(...)` returns a `Terminal` port** (`send`, `wait`, `keep_awake`, `kill`). `keep_awake` sits on
  the terminal, so `Box` grows by one method only. Tests use a real pseudo-terminal with bash
  (`tests/host_box.py`), so raw mode, echo and the marker run for real offline.
- **The start line** is `mkdir -p <logs> && stty raw -echo && printf '%s%s\n' <a> <b> && exec <cmd> 2><log>; exit $?`.
  The marker is printed in two halves, so the shell's echo of this line never contains it. stderr goes to the
  log with `2>`, not `2>>`, so each start's tail shows only that start. If `exec` fails (say, command not
  found), `exit $?` closes the terminal with 127. A start line over 4,000 bytes is refused, since it's typed
  while the terminal is still in cooked mode. `spawn` returns only after the marker arrived, so nothing is
  written before raw mode is on.
- **Logs live in `<home>/.agentspace/mcp/<server_id>.log`**, next to the workspace and not inside it.
- **A broken pipe on write** is the usual way a stopped sandbox shows up (the spike: handles "noticed nothing
  until we used them"). The client then kills the process. Every waiting call fails with the same "the
  session's computer stopped or restarted" error, and the next call reconnects.
- **A connection reconnects through the latest run's workspace.** A connect still running after its run ended
  doesn't send `workspace_status` events into that finished run.
- **The settings-page Test** allows 120 s for start and handshake (was 60), plus the sandbox's own open or wake.
  The Next.js proxy's 30 s default timeout is raised to 600 s, so a first test that creates the sandbox and
  downloads the server with `npx` isn't cut off.
- **Found on a real sandbox (2026-12-02):**
  - Daytona's terminal drops the connection, with no exit code, on any single WebSocket message over about
    64 KiB: 64,000 bytes got through and 70,000 didn't. The spike only tried up to 10 KB. `DaytonaTerminal.send`
    now sends at most 32 KiB per message, in order, under a lock. `test_spawn_talks_both_ways...[daytona]`
    sends a 200 KB line.
  - After a stop, Daytona refuses a new terminal on the stopped sandbox (HTTP 400). `spawn` then opens the
    sandbox again, which wakes it, and retries once. So the first call after a stop works in the same run,
    instead of failing once.
  - The sandbox's interactive shell is zsh. The start line works there as it does in bash.
  - `@modelcontextprotocol/server-filesystem` in a real sandbox: connected in about 8 s with 16 tools; a
    104 KB write landed intact (sha256); the log held its stderr; closing left no server process.
  - A call in flight when the sandbox stopped failed 2.3 s later with the "computer stopped" error. It wasn't
    retried, and the next call reconnected in about 6 s, wake included.

## Build notes (change 2, 2026-12-02)
Remote (HTTP) servers. Where the build differs from, or adds to, section 3:
- **Modules.** `McpClient` (`mcp/client.py`) holds the protocol both transports share: the handshake, listing
  and calling. `StdioClient` and `HttpClient` (`mcp/http.py`) only send and receive. The manager's config is
  `StdioServer | HttpServer`, and `connect` picks the transport. A remote connect never touches the run's
  workspace, so it doesn't open or wake a sandbox, and a remote server's Test makes no test sandbox.
- **The address guard (`mcp/egress.py`)** is an httpx transport, after CompanyOS's `ssrf-guard.ts` and
  `safeEgressFetch`. Every request resolves the host, refuses it if *any* address isn't public, then connects
  to the checked IP (TLS still checks the certificate against the name, through httpcore's `sni_hostname`). So
  DNS rebinding gains nothing. "Public" is Python's `is_global` minus multicast, and IPv6 forms that carry an
  IPv4 address (mapped, 6to4, NAT64, IPv4-compatible) are judged by that IPv4 address. The client turns off
  `trust_env`, since an environment proxy would connect to the name itself, around the guard.
- **Redirects** are followed only on the same site (scheme, host and port), at most 5, and each hop is a new
  guarded request. A redirect to another site is refused with "save that URL instead", because the user's
  headers (tokens) would follow it. httpx strips only `Authorization` on such a redirect, not other headers.
- **Only `https` URLs, with no user name or password in them.** A URL can't point at this machine anyway
  (the guard), so plain `http` would only send tokens unencrypted. A self-hoster can't use a server on their
  own network; a setting to allow that can come later if asked for.
- **Secrets.** The URL is encrypted too (some providers put a key in it), and it's shown to its owner like
  stdio env is. Header values are encrypted and never returned: the API sends `header_names`. On edit, a
  header sent as `null` keeps its saved value, and a name left out is removed. A server's kind (command or
  URL) can't change in place. Moving the URL to another site (scheme, host or port) needs every header's value
  typed again in the same change, or the saved token would follow it there unseen. Error messages and logs
  never quote the URL's query, where a key may be. The table gains `url` and `headers`; `command` becomes nullable, with a check
  constraint that exactly one of `command` and `url` is set.
- **Not built yet, compared with pi:** the GET stream for messages the server starts on its own, resuming a
  broken event stream with `Last-Event-ID`, and OAuth sign-in (ADR-017 stage 3). A 401 says sign-in servers
  aren't supported yet. A server request inside a response stream gets an answer: `ping`, and "method not
  found" for the rest. The older HTTP+SSE transport (`/sse` URLs) isn't supported, and a 404 or 405 says so.
- **An expired session** (404 with a session id) closes the client, so the call fails once and the next call
  reconnects, as a dead stdio process does. It isn't retried silently, since a tool call may already have acted.
- **Limits.** Replies and events are capped at 16 MB (pi's default), counting each `data:` line's break, so a flood
  of empty lines can't slip past. An error body is cut to its first 8 KB, and
  an HTML error page isn't quoted at all. The settings-page Test allows 30 s for a remote server (120 s for
  stdio, which may download first).
- **Tested against a real server:** `https://mcp.deepwiki.com/mcp` (no account) connected through the guard,
  with TLS to the pinned IP behind Cloudflare. It listed 3 tools, and `read_wiki_structure`
  returned its result. `https://localhost/mcp` and `https://169.254.169.254/` were refused before any request.
