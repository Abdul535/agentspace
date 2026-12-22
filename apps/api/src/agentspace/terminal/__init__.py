"""The in-browser terminal (ADR-062, ADR-080): an interactive shell in a session's workspace, over a WebSocket that may
land on any API server.

- `computer.py` finds where the shell runs (a folder here, or the session's sandbox) without waking it.
- `local.py` is a pseudo-terminal on this server, for the local backend.
- `store.py` holds what every API server shares in Redis: one-use tickets, each user's open terminals, and each
  terminal's record, lease, output log and input queue.
- `hub.py` runs this server's terminals (output ring, idle and reconnect timers, who is attached), takes over a shell
  whose server stopped, and hands each socket an attachment.
- `attachment.py` is what a socket gets, wherever the shell runs: ready, the shell's output, how it ended.
- `log.py` copies the output of a terminal this server runs into its log in Redis.
- `relay.py` serves a socket for a terminal another server runs, through the terminal's log and queue.
- `api/terminal.py` is the HTTP route that hands out a ticket and the WebSocket that carries the bytes.
"""
