# Step 60 spike: carrying a stdio MCP server's messages into a Daytona sandbox

- **Date:** 2026-12-01
- **Script:** `apps/api/scripts/spike_daytona_mcp.py` (daytona 0.232.0, default snapshot: Python 3.14, node)
- **Question:** our agent loop stays on our server (ADR-004). Can a Daytona connection carry newline-delimited
  JSON-RPC both ways to an MCP server running in the session's sandbox, and what happens when the sandbox sleeps?

## Pipes tried

1. **`pty-cooked`**: Daytona's terminal WebSocket (`create_pty_session`), echo off (`stty -echo`).
2. **`pty-raw`**: the same terminal after `stty raw -echo`.
3. **`session`**: a background session command; stdin by HTTP (`send_session_command_input`), stdout and
   stderr on the log WebSocket (`get_session_command_logs_async`).

## Results

| Check | pty-cooked | pty-raw | session |
|---|---|---|---|
| Handshake + `tools/list` | ok | ok | ok |
| 4,000-char line | **lost**: the terminal cuts input lines at 4,095 bytes | intact | **wrong reply** (see below) |
| 10,000-char line | **lost** (same) | intact | **wrong reply** |
| UTF-8, emoji, tab | intact | intact | intact |
| Secret passed as env | reached the server | reached the server | reached the server |
| Round trip, median of 10 | 234–298 ms | 280–288 ms | 263–267 ms |
| Non-JSON noise on stdout | 2 (`bad json (4095 chars)` from the server's stderr) | 0 | 0 |
| stderr separate | no: one stream | no: one stream | yes |

- **The session pipe writes our input back into the command's stdout log.** Our own request (same `id`,
  `"method": "tools/call"`) came back as if the server had sent it. Small messages hid it because the real
  reply arrived in the same chunk and overwrote it. An echoed request can't be told apart from a request the
  server sends us (MCP servers may send requests too), so this pipe is out unless that echo can be turned off.
- **Cooked terminal mode truncates long lines** at 4,095 bytes (the Linux terminal line limit), so any tool
  call with a big argument is lost. Raw mode removes the limit.
- **A terminal merges stderr into stdout.** MCP servers log to stderr, so the start command must redirect
  stderr to a file (`2>/tmp/mcp-<name>.log`), or the logs mix with the JSON.

## Sleep and wake (all three pipes open, `auto_stop_interval=1`)

- **An open connection doesn't keep the sandbox awake.** It was `STOPPED` after 150 s idle with all three
  WebSockets open. While an MCP server is connected, we must ping it (`refresh_activity`), as `bash` already does.
- **A stop kills the servers.** After the stop, every pipe was disconnected. The session's log WebSocket
  closed with code 1006, but the terminal handles noticed nothing until we used them. After waking (1–8 s),
  `pgrep` found **0** servers. Old pipes failed (`DaytonaConnectionError`, `DaytonaProcessNotFoundError`), and
  reconnecting to the old terminal by id was refused.
- So after a wake: start every MCP server again and redo the handshake. Any call that was in flight is lost
  and must come back to the model as a tool error, never retried (the server may already have acted).

## Conclusion

**The raw terminal (`pty-raw`) is usable** for step 60's stdio servers:
- Clean JSON both ways, long lines, UTF-8.
- Secrets travel as a WebSocket subprotocol, not in the URL.
- About 0.3 s per message.

Conditions:
1. `stty raw -echo`, and start the server with `exec`. Drop everything before a one-time marker printed just
   before `exec`, not a fixed 2 s wait.
2. Redirect the server's stderr to a log file.
3. Keep the sandbox awake while an MCP call is in flight. ADR-036 chose this over pinging while a server is
   merely connected, so an idle session still stops.
4. Treat a closed terminal as "server gone": mark it disconnected, start it again on the next call, and
   return a tool error for a call that was in flight.

Idea B (our own program in the sandbox) isn't needed to get a clean pipe. It's still the fallback if the
terminal turns out unreliable under load. That wasn't tested here: one server, one session, no concurrency.
