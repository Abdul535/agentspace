"""The main process of a local Docker sandbox (ADR-106): stops it when idle, and lets the browser reach its apps.

`workspace/docker.py` copies this file into the container, whose own Python runs it, so it uses only the standard
library and nothing of ours. It does the two jobs Daytona's daemon and proxy do for a real sandbox:

- **Idle stop:** it exits, which stops the container, once `ACTIVE_FILE` hasn't been touched for a while. The timer is
  in here, so it works even when the API that made the sandbox is gone.
- **Previews:** one port published on the host serves every app. The browser asks for `<port>-<container id>.localhost`,
  and the connection is passed to that port on this container's loopback, where a dev server listens.
"""

import asyncio
import contextlib
import os
import re
import sys
import time

ACTIVE_FILE = "/tmp/.agentspace-active"
"""Touched by every call into the sandbox; its age is how long the sandbox has been idle."""
GUEST_PORT = 2280
"""Daytona's daemon has this port in a real sandbox, so an app that can't have it here couldn't there either."""
HEAD_SECONDS = 30
"""How long a browser may take to send a request's headers."""
# The app's port and this container's id, from a request's Host header.
HOST = re.compile(rb"^host:[ \t]*(\d{1,5})-([0-9a-z]+)\.localhost(?::\d+)?[ \t]*\r$", re.IGNORECASE | re.MULTILINE)


def touch() -> None:
    """Count this moment as activity."""
    with open(ACTIVE_FILE, "a"):
        os.utime(ACTIVE_FILE)


async def stop_when_idle(idle_seconds: float) -> None:
    """Return once nothing has touched `ACTIVE_FILE` for `idle_seconds`."""
    touch()  # a woken sandbox still has the file from before it slept
    while True:
        try:
            idle = time.time() - os.stat(ACTIVE_FILE).st_mtime
        except FileNotFoundError:  # a command emptied /tmp, so something was active
            touch()
            idle = 0
        if idle >= idle_seconds:
            return
        await asyncio.sleep(min(15, idle_seconds - idle))


async def pump(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    """Copy bytes one way until the sender is done, then tell the receiver so."""
    with contextlib.suppress(OSError):
        while data := await reader.read(64 * 1024):
            writer.write(data)
            await writer.drain()
        writer.write_eof()


async def connect(port: int) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
    """The app on `port`, on either loopback: some dev servers listen on IPv6 only."""
    try:
        return await asyncio.open_connection("127.0.0.1", port)
    except OSError:
        return await asyncio.open_connection("::1", port)


async def refuse(writer: asyncio.StreamWriter, status: str, text: str) -> None:
    """Answer with a plain page that says what to do."""
    body = text.encode()
    head = f"HTTP/1.1 {status}\r\nContent-Type: text/plain; charset=utf-8\r\nContent-Length: {len(body)}\r\n"
    writer.write(head.encode() + b"Connection: close\r\n\r\n" + body)
    await writer.drain()


async def relay(reader: asyncio.StreamReader, writer: asyncio.StreamWriter, token: str) -> None:
    """One browser connection: read which app its first request is for, then pass everything through both ways.

    Later requests on the connection are for the same app: a browser never shares one between hosts.
    """
    try:
        try:
            head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), HEAD_SECONDS)
        except (TimeoutError, asyncio.IncompleteReadError, asyncio.LimitOverrunError):
            return
        host = HOST.search(head)
        # The id is the link's credential: without it, any web page could reach the apps through the user's browser.
        if host is None or host[2].decode() != token:
            await refuse(writer, "404 Not Found", "This preview link isn't valid. Open it again from the chat.")
            return
        touch()
        try:
            app_reader, app_writer = await connect(int(host[1]))
        except (OSError, OverflowError):  # OverflowError: not a port number
            text = f"Port {int(host[1])} isn't answering. Ask the agent to start the app, then reload."
            await refuse(writer, "502 Bad Gateway", text)
            return
        try:
            app_writer.write(head)
            await asyncio.gather(pump(reader, app_writer), pump(app_reader, writer))
        finally:
            app_writer.close()
    except OSError:
        pass  # the browser left
    finally:
        writer.close()


async def main(idle_seconds: float) -> None:
    """Serve previews until the sandbox has been idle for `idle_seconds`."""
    token = os.uname().nodename  # Docker names a container's host after the start of its id
    # Not `async with`: closing one waits for its open connections, and an idle sandbox must stop despite them.
    server = await asyncio.start_server(lambda r, w: relay(r, w, token), "0.0.0.0", GUEST_PORT)
    await stop_when_idle(idle_seconds)
    server.close()


if __name__ == "__main__":
    asyncio.run(main(float(sys.argv[1])))
