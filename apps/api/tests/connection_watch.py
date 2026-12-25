"""Catches one asyncio task holding two pooled database connections at once (ADR-074).

A request that holds its connection and then takes a second one deadlocks the pool under load: with N connections,
N such requests each hold one and wait for one that never frees up, and all of them fail after the pool timeout.
`conftest.py` runs a `ConnectionWatch` around every test and fails the test if it saw that.
"""

import asyncio
import sys
import threading
from dataclasses import dataclass
from pathlib import Path
from types import FrameType, TracebackType
from typing import Any

import greenlet
from sqlalchemy import event
from sqlalchemy.engine import Connection, Engine
from sqlalchemy.pool import ConnectionPoolEntry, Pool

HOLD = "agentspace_test_hold"
"""Prefix of the key a watch keeps its `Hold` under in a connection's `info` dict (SQLAlchemy's per-connection data)."""

API_ROOT = Path(__file__).resolve().parents[1]
# Only our own frames go in a report: the app's code and the tests that drive it.
OWN_CODE = (str(API_ROOT / "src"), str(API_ROOT / "tests"))
WHERE_FRAMES = 6
"""How many of our innermost frames a report shows for each connection."""


# TS: @dataclass writes the constructor from the fields; eq=False compares holds by identity, as JS compares objects.
@dataclass(eq=False)
class Hold:
    """One checked-out connection: the task that holds it, and where that task took it or last ran a statement."""

    task: asyncio.Task[Any]
    where: str
    entry: ConnectionPoolEntry
    """The pool's slot it holds, which keeps its identity when its connection is replaced."""


class ConnectionWatch:
    """Watches every SQLAlchemy pool and records each time one asyncio task comes to hold two connections at once.

    A task holds a connection from its checkout until its checkin. A statement run on it from another task (an
    SSE body using the request's session) moves it to that task, which then holds it.
    """

    def __init__(self) -> None:
        # Pool events fire on TestClient's portal thread as well as the test's own.
        self.lock = threading.Lock()
        self.held: dict[asyncio.Task[Any], list[Hold]] = {}
        self.problems: list[str] = []
        # A key of its own, so a watch inside a test doesn't overwrite the autouse watch's holds.
        self.key = f"{HOLD}:{id(self)}"

    # TS: `__enter__`/`__exit__` make it usable in a `with` block, like a disposable with `[Symbol.dispose]`.
    def __enter__(self) -> "ConnectionWatch":
        event.listen(Pool, "checkout", self.checkout)
        event.listen(Pool, "checkin", self.checkin)
        event.listen(Engine, "before_cursor_execute", self.execute)
        return self

    def __exit__(self, kind: type[BaseException] | None, error: BaseException | None, tb: TracebackType | None) -> None:
        event.remove(Pool, "checkout", self.checkout)
        event.remove(Pool, "checkin", self.checkin)
        event.remove(Engine, "before_cursor_execute", self.execute)

    def checkout(self, dbapi_connection: object, entry: ConnectionPoolEntry, proxy: object) -> None:
        """A connection left the pool: the current task holds it now."""
        task = current_task()
        if task is None:
            return  # sync code (a migration): no task to blame
        with self.lock:
            # The ping found the slot's connection dead (`ping_before_use`), and the pool checks the same slot out
            # again with a new one: still one connection, and the replaced one's `info` is gone.
            again = next((hold for hold in self.held.get(task, []) if hold.entry is entry), None)
            if again is not None:
                entry.info[self.key] = again
                return
            hold = Hold(task, where(), entry)
            entry.info[self.key] = hold
            self.take(hold)

    def checkin(self, dbapi_connection: object, entry: ConnectionPoolEntry) -> None:
        """A connection went back to the pool, from whichever task closed it."""
        with self.lock:
            # TS: `.pop(key, None)` is `map.get(key)` then `map.delete(key)`, with no error when it's missing.
            hold = entry.info.pop(self.key, None)
            if hold is not None:
                self.drop(hold)

    def execute(self, conn: Connection, cursor: object, statement: str, *rest: object) -> None:
        """A statement runs: if another task runs it, that task holds the connection from now on."""
        task = current_task()
        hold = conn.info.get(self.key)
        if task is None or hold is None or hold.task is task:
            return
        with self.lock:
            self.drop(hold)
            hold.task = task
            hold.where = where()
            self.take(hold)

    def holding(self) -> int:
        """How many connections the current task holds now: a fake vendor checks it's called holding none."""
        task = current_task()
        with self.lock:
            return len(self.held.get(task, [])) if task is not None else 0

    def take(self, hold: Hold) -> None:
        """Record that `hold.task` holds this connection, and a problem if it already held another."""
        # TS: `setdefault` is `map.get(task)`, first storing `[]` there when it's missing.
        mine = self.held.setdefault(hold.task, [])
        if mine:
            self.problems.append(
                f"Task {hold.task.get_name()!r} took a second database connection while it held one.\n"
                f"  Held since:  {mine[0].where}\n"
                f"  Then took:   {hold.where}"
            )
        mine.append(hold)

    def drop(self, hold: Hold) -> None:
        """Forget that `hold.task` holds this connection; a task holding nothing is forgotten too."""
        mine = self.held.get(hold.task, [])
        if hold in mine:
            mine.remove(hold)
        if not mine:
            self.held.pop(hold.task, None)


def current_task() -> asyncio.Task[Any] | None:
    """The asyncio task running now, or None outside one (sync code, or a thread with no event loop)."""
    try:
        return asyncio.current_task()
    except RuntimeError:
        return None


def where() -> str:
    """Our innermost frames that led here, innermost first, as `file:line in function` joined by ` < `."""
    frames: list[str] = []
    frame: FrameType | None = sys._getframe(1)
    current = greenlet.getcurrent()
    # SQLAlchemy runs the pool inside a greenlet; the code that awaited it is on the parent greenlet's stack.
    while frame is not None or current.parent is not None:
        if frame is None:
            current = current.parent
            frame = current.gr_frame
            continue
        file = frame.f_code.co_filename
        # The watch's own frames would open every report, so they're left out (by module, not by file name).
        if file.startswith(OWN_CODE) and frame.f_globals.get("__name__") != __name__:
            frames.append(f"{Path(file).relative_to(API_ROOT)}:{frame.f_lineno} in {frame.f_code.co_name}")
            if len(frames) == WHERE_FRAMES:
                break
        frame = frame.f_back
    return " < ".join(frames) or "(no frame of ours)"
