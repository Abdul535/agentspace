"""The in-browser terminal (ADR-062): an interactive shell in a session's workspace, over a WebSocket.

- `computer.py` finds where the shell runs (a folder here, or the session's sandbox) without waking it.
- `local.py` is a pseudo-terminal on this server, for the local backend.
- `store.py` holds what every API server shares in Redis: one-use tickets and each user's open terminals.
- `hub.py` keeps this server's live terminals: output buffer, idle and reconnect timers, who is attached.
- `api/terminal.py` is the HTTP route that hands out a ticket and the WebSocket that carries the bytes.
"""
