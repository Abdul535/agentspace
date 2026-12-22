"""The load-test scenarios. Each sets up its chats first, then runs its load while the sampler reads the servers.

- `burst_send`: many prompts sent at the same moment, the cliff of scaling item #1 (a request holding two database
  connections).
- `open_streams`: many chat streams held open while a few runs start and stop, the cliff of item #2 (one Redis
  connection per open stream).
- `steady`: people using the app for a while: the sidebar polling, chats opened, prompts sent and replies read.
- `long_chat`: one chat with thousands of messages opened again and again, the cost of item #5 (the whole transcript
  read for every open).
- `terminal_reload`: a terminal's page reloaded again and again, each reload landing on another API server, the bug of
  item #8 (a shell only the server that started it could reach).
- `schedule_burst`: hundreds of schedules due at the same moment while people keep typing, the problem of item #10
  (scheduled runs filling every worker slot ahead of people's prompts).
- `flood`: people using the app while one more user's script asks for a chat hundreds of times a second, the problem
  of item #11 (no request rate limit, so one client's flood is everyone's slowdown).
- `big_downloads`: a hundred downloads at once of one big workspace file, the cliff of item #12 (every download held
  whole in the API's memory while it was sent).
"""

import asyncio
import contextlib
import itertools
import json
import os
import random
import re
import uuid
from collections import Counter
from collections.abc import Awaitable, Callable, Iterable, Iterator
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path

import httpx
from websockets.asyncio.client import connect
from websockets.exceptions import WebSocketException
from websockets.typing import Subprotocol

from agentspace.evals.signin import SignIn
from loadtest.client import FLOODED_SESSION, SEND, Api
from loadtest.fake_model import MODEL, ReplyShape, prompt
from loadtest.report import Call, Recorder, error_summary, gauge
from loadtest.sampler import Sampler
from loadtest.seed import fire_counts, seed_due_schedules, seed_transcript

SETUP_AT_ONCE = 4
"""Setup calls in flight at once: few enough that setting up never trips the limits a scenario measures."""
IDLE_POLL_SECONDS = 30.0
RUNNING_POLL_SECONDS = 3.0
"""How often the sidebar asks for its chats' status: `useSessionStatus` in `apps/web/src/lib/api/queries.ts`. Keep in
step."""
NEW_CHAT_SHARE = 0.2
"""How often a person in `steady` starts a new chat instead of going back to one of theirs."""
STOP_AFTER_SECONDS = 1.0
"""How long a churned run streams before its person presses Stop."""
STOPPED_WITHIN_SECONDS = 30.0
"""How long a churned run may take from its prompt to its end, Stop included, before it counts as a `timeout`."""
WRAP_UP_SECONDS = 10.0
"""How long after the hold ends a churned run still in flight may take to end, so a failed Stop can't stretch the
load by `STOPPED_WITHIN_SECONDS`; a healthy start-and-stop takes about a second."""
TERMINAL_SECONDS = 15.0
"""How long a terminal socket may take to attach and answer a command before it counts as a `timeout`."""
TERMINAL_PROTOCOLS = ("agentspace.terminal.v1", "agentspace.ticket.")
"""The terminal socket's subprotocol, and the prefix of the second one that carries the ticket (`api/terminal.py`)."""
OPEN_TERMINAL = "WS /terminal/connect (new shell)"
RELOAD_TERMINAL = "WS /terminal/connect (reload)"
SHELL_PID = re.compile(rb"PID=(\d+)")
"""What `echo PID=$$` prints: the shell's process id, which says which shell answered."""
FIRED_WITHIN_SECONDS = 120.0
"""How long the worker's scheduler may take to fire every seeded schedule before `schedule-burst` gives up."""
PERSON_WAIT_SECONDS = 30.0
"""How long a person's prompt in `schedule-burst` may take from sending to its reply's end before it counts as a
`timeout`: long enough for a reply, far too long to wait for a free worker."""
FLOOD_IN_FLIGHT = 64
"""The most requests `flood`'s script has in flight at once, like a client's connection pool: with that many waiting it
waits too, so an API that slows down slows it down instead of piling up sockets on both sides."""
BIG_FILE = "big-download.bin"
"""The workspace file `big_downloads` downloads."""
MIB = 1024 * 1024


class ScenarioError(Exception):
    """The scenario couldn't set itself up, so it measured nothing; says what failed."""


# TS: @dataclass writes the constructor from the annotated fields below.
@dataclass
class Bench:
    """What a scenario runs with: the API's HTTP client, its sign-in, the recorder and a way to sample the servers."""

    http: httpx.AsyncClient
    recorder: Recorder
    signin: SignIn | None
    """Signs a token for each new user; None on a no-login API, where every simulated user is the one local user."""
    measure: Callable[[], Sampler]
    """A new sampler, for `async with bench.measure() as sampler:` around the load."""
    database_url: str
    """The database under test, for a scenario that writes its chats' history straight into it."""
    apis: tuple[str, ...]
    """Every API server's address, the one `http` calls first."""
    https: tuple[httpx.AsyncClient, ...] = ()
    """A client per API server, in the order of `apis`; empty for `http` alone."""
    users_made: Iterator[int] = field(default_factory=itertools.count)
    """Counts the users made, so each new one calls the next API server in turn."""
    data_dir: Path | None = None
    """The API's data folder (`AGENTSPACE_DATA_DIR`), for a scenario that writes a chat's workspace files; None with
    `--api-url`."""

    def user(self) -> Api:
        """A new simulated user: a fresh user id with its own token, or the local user on a no-login API.

        Each calls one API server, the next one in turn from the first, as a load balancer spreads browsers.
        """
        token = self.signin.token(str(uuid.uuid4())) if self.signin is not None else None
        clients = self.https or (self.http,)
        return Api(clients[next(self.users_made) % len(clients)], self.recorder, token)

    @property  # TS: a getter: `bench.people`, no call
    def people(self) -> str:
        """How the title names the simulated users."""
        return "users" if self.signin is not None else "chats of the one local user"


@dataclass(frozen=True)  # TS: frozen=True makes instances read-only, like Readonly<T>
class Outcome:
    """What a scenario found besides its calls: what ran, its own findings, and the server samples."""

    title: str
    notes: list[str]
    sampler: Sampler
    runs: int | None
    """Runs that went from prompt to end during the load, to give Redis commands per run; None when runs that
    started before the load (open-streams' held ones) make that number meaningless."""


async def burst_send(bench: Bench, *, sends: int, shape: ReplyShape) -> Outcome:
    """`sends` users send a prompt at the same moment, then read their replies to the end."""
    users = [bench.user() for _ in range(sends)]
    chats = await new_chats(bench.recorder, users)
    go = asyncio.Event()  # TS: like a promise anyone can resolve with `go.set()`; `await go.wait()` waits for it

    async def send(user: Api, chat: str) -> Call:
        """Wait at the line, then send and read the reply."""
        await go.wait()
        return await user.send(chat, prompt(shape))

    bench.recorder.phase = "load"
    # TS: `async with` is like `await using`: the sampler starts here and stops when the block ends, even on an error.
    async with bench.measure() as sampler:
        # TS: like Promise.all over the tasks it starts, but it also cancels the others if one throws.
        async with asyncio.TaskGroup() as group:
            sending = [group.create_task(send(user, chat)) for user, chat in zip(users, chats, strict=True)]
            await asyncio.sleep(0.1)  # every task is waiting on `go` by now
            go.set()
    answered = sum(task.result().ok for task in sending)
    return Outcome(
        title=f"burst-send: {sends} prompts sent at the same moment by {sends} {bench.people}",
        notes=[f"{answered} of {sends} were queued and answered to the end."],
        sampler=sampler,
        runs=answered,
    )


async def open_streams(bench: Bench, *, streams: int, chats: int, hold: float, ramp: float, churn: int) -> Outcome:
    """`streams` chat streams opened over `ramp` seconds on `chats` running chats and held for `hold` seconds, while
    `churn` other users keep starting a run and stopping it."""
    # One piece a second, for longer than the setup, the ramp and the hold together; stopped once the hold ends.
    long_run = ReplyShape(pieces=int(ramp + hold) + 120, piece_ms=1000)
    holders = [bench.user() for _ in range(chats)]
    churners = [bench.user() for _ in range(churn)]
    held_chats = await new_chats(bench.recorder, holders)
    churn_chats = await new_chats(bench.recorder, churners)
    everyone = list(zip(holders + churners, held_chats + churn_chats, strict=True))
    try:
        # TS: partial(f, a, b=1) is `() => f(a, { b: 1 })`: a call to make later.
        start = [
            partial(user.send, chat, prompt(long_run), stop_at="agent_start")
            for user, chat in zip(holders, held_chats, strict=True)
        ]
        started = await at_most(SETUP_AT_ONCE, start)
        if failed := [call for call in started if not call.ok]:  # TS: `:=` assigns and tests at once
            raise ScenarioError(f"{len(failed)} of {chats} chats couldn't start their run: {error_summary(failed)}.")

        loop = asyncio.get_running_loop()
        bench.recorder.phase = "load"
        async with bench.measure() as sampler, asyncio.TaskGroup() as group:
            until = loop.time() + ramp + hold
            watching = [
                group.create_task(watch_later(holders[i % chats], held_chats[i % chats], ramp * i / streams, until))
                for i in range(streams)
            ]
            for user, chat in zip(churners, churn_chats, strict=True):
                group.create_task(churn_until(user, chat, until))
    finally:
        # Stop every run still going (the held ones, a churned one whose Stop failed), even when the load failed.
        bench.recorder.phase = "cleanup"
        await at_most(SETUP_AT_ONCE, [partial(user.stop, chat) for user, chat in everyone])

    watched = [task.result() for task in watching]
    held = sum(call.ok for call in watched)
    notes = [
        f"{streams} streams opened over {ramp:.0f} s on {chats} running chats and held for {hold:.0f} s: "
        f"{held} stayed open to the end"
        + (f", {streams - held} failed ({error_summary(watched)})." if held < streams else ".")
    ]
    if churn:
        sends = [call for call in bench.recorder.of("load") if call.route == SEND]
        stopped = sum(call.ok for call in sends)
        notes.append(
            f"Meanwhile {other_users(churn)} sent {len(sends)} prompts, each to start a run and press Stop: "
            f"{stopped} ran and stopped cleanly."
        )
    return Outcome(
        title=f"open-streams: {streams} chat streams held open, {other_users(churn)} starting and stopping runs",
        notes=notes,
        sampler=sampler,
        runs=None,
    )


def other_users(count: int) -> str:
    """`1 other user` or `2 other users`."""
    return f"{count} other user" + ("" if count == 1 else "s")


async def watch_later(user: Api, chat: str, delay: float, until: float) -> Call:
    """Open the chat's stream after `delay` seconds, as one more open tab, and hold it until `until`."""
    await asyncio.sleep(delay)
    return await user.watch(chat, until=until)


async def churn_until(user: Api, chat: str, until: float) -> None:
    """Start a run, let it stream a moment, press Stop, and again, until `until`."""
    loop = asyncio.get_running_loop()
    long_run = ReplyShape(pieces=600, piece_ms=1000)
    while loop.time() < until:
        timeout = min(STOPPED_WITHIN_SECONDS, until + WRAP_UP_SECONDS - loop.time())
        await start_and_stop(user, chat, long_run, timeout=timeout)
        await asyncio.sleep(STOP_AFTER_SECONDS)


async def start_and_stop(user: Api, chat: str, shape: ReplyShape, *, timeout: float) -> None:
    """Send a prompt, press Stop once a worker has started its run, and read its stream to the end; a run not over
    `timeout` seconds after the prompt fails as `timeout`."""
    started = asyncio.Event()

    def on_event(kind: str) -> None:
        """Note when the worker starts the run."""
        if kind == "agent_start":
            started.set()

    send = user.send(chat, prompt(shape), expect="aborted", on_event=on_event, timeout=timeout)
    sending = asyncio.create_task(send)
    waiting = asyncio.create_task(started.wait())
    await asyncio.wait({sending, waiting}, return_when=asyncio.FIRST_COMPLETED)
    waiting.cancel()
    if sending.done():
        # It failed before a run started. A chat still busy with an earlier run (a Stop that failed) gets Stop
        # pressed, as its person would, so the next prompt can start one.
        if sending.result().error == "http 409":
            await user.stop(chat)
        return
    await asyncio.sleep(STOP_AFTER_SECONDS)
    await user.stop(chat)
    await sending


async def steady(
    bench: Bench,
    *,
    users: int,
    duration: float,
    think: tuple[float, float],
    shape: ReplyShape,
    seed: int,
    existing: int = 0,
) -> Outcome:
    """`users` people for `duration` seconds: each sidebar polls while they open chats, send prompts and read
    the replies, with `think` seconds (a random span) between one reply and their next prompt. Each person starts
    with `existing` empty chats, made before the load, so their chat list is as long as a regular's."""
    loop = asyncio.get_running_loop()
    people = [bench.user() for _ in range(users)]
    made = await new_chats(bench.recorder, [person for person in people for _ in range(existing)])
    # TS: like Array.from({ length: users }, (_, i) => made.slice(i * existing, (i + 1) * existing)).
    theirs = [made[i * existing : (i + 1) * existing] for i in range(users)]
    bench.recorder.phase = "load"
    async with bench.measure() as sampler, asyncio.TaskGroup() as group:
        until = loop.time() + duration
        # People arrive over the first quarter of the run (10 s at most), not all in the same instant.
        ramp = min(10.0, duration / 4)
        visits = [
            group.create_task(visit(person, random.Random(seed + i), until, ramp, think, shape, theirs[i]))
            # TS: enumerate gives [index, item] pairs, like array.entries().
            for i, person in enumerate(people)
        ]
    replies = sum(task.result() for task in visits)
    new = sum(call.ok for call in bench.recorder.of("load") if call.route == "POST /sessions")
    before = f" Each started with {existing} chats." if existing else ""
    return Outcome(
        title=(
            f"steady: {users} {bench.people} for {duration:.0f} s, thinking {think[0]:g}-{think[1]:g} s between prompts"
        ),
        notes=[f"{replies} replies read to the end ({replies / duration:.1f} a second); {new} chats made.{before}"],
        sampler=sampler,
        runs=replies,
    )


async def visit(
    user: Api,
    rng: random.Random,
    until: float,
    ramp: float,
    think: tuple[float, float],
    shape: ReplyShape,
    existing: list[str],
) -> int:
    """One person until `until`: their sidebar polls while they open chats (their `existing` ones among them), send
    prompts and read the replies.

    Returns how many replies they read to the end.
    """
    loop = asyncio.get_running_loop()
    await asyncio.sleep(rng.uniform(0, ramp))
    sidebar = Sidebar(user)
    chats = list(existing)
    replies = 0
    # The sidebar polls beside the person until `until`; the group waits for it, or cancels it if they fail.
    async with asyncio.TaskGroup() as group:
        group.create_task(sidebar.poll(until))
        while True:
            await asyncio.sleep(rng.uniform(*think))
            if loop.time() >= until:
                break
            if not chats or rng.random() < NEW_CHAT_SHARE:
                chat = await user.create_chat(MODEL)
                if chat is None:
                    continue
                chats.append(chat)
                sidebar.refresh()
            else:
                chat = rng.choice(chats)
            await user.load_chat(chat)
            call = await user.send(chat, prompt(shape), on_event=sidebar.follow)
            replies += call.ok
            # When a run ends the chat refetches itself and the status, which moved (`use-agent-run.ts`).
            sidebar.refresh()
            await user.load_chat(chat)
    return replies


async def schedule_burst(
    bench: Bench,
    *,
    schedules: int,
    users: int,
    duration: float,
    think: tuple[float, float],
    shape: ReplyShape,
    scheduled: ReplyShape,
    seed: int,
) -> Outcome:
    """`schedules` schedules, each on a chat of its own user, fall due at the same moment; once the worker's scheduler
    has fired them all, `users` people send prompts on their own chats for `duration` seconds, with `think` seconds
    (a random span) between a reply and their next prompt.

    Measures how soon a person's run starts while the scheduled runs, `scheduled`-shaped replies, wait for a worker.
    """
    loop = asyncio.get_running_loop()
    owners = [bench.user() for _ in range(schedules)]
    people = [bench.user() for _ in range(users)]
    owned = await new_chats(bench.recorder, owners)
    theirs = await new_chats(bench.recorder, people)
    begun = loop.time()
    await seed_due_schedules(bench.database_url, owned, prompt(scheduled, "A scheduled check."))
    await until_fired(bench.database_url, schedules)
    fired_in = loop.time() - begun
    bench.recorder.phase = "load"
    async with bench.measure() as sampler, asyncio.TaskGroup() as group:
        until = loop.time() + duration
        for i, (person, chat) in enumerate(zip(people, theirs, strict=True)):
            group.create_task(keep_prompting(person, chat, random.Random(seed + i), until, think, shape))
    outcomes, statuses = await fire_counts(bench.database_url)
    sends = [call for call in bench.recorder.of("load") if call.route == SEND]
    started = sum("agent_start" in call.marks for call in sends)
    never = f", {len(sends) - started} never did within {PERSON_WAIT_SECONDS:.0f} s." if started < len(sends) else "."
    # TS: like Object.entries(counts).map(([k, n]) => `${n} ${k}`).join(", "), largest first.
    by_status = ", ".join(f"{count} {status}" for status, count in statuses.most_common())
    return Outcome(
        title=(
            f"schedule-burst: {schedules} schedules due at once, then {users} {bench.people} typing for "
            f"{duration:.0f} s"
        ),
        notes=[
            f"The scheduler fired all {schedules} in {fired_in:.1f} s: "
            + ", ".join(f"{count} {outcome}" for outcome, count in outcomes.most_common())
            + ".",
            f"People sent {len(sends)} prompts: {started} started{never}"
            + " The time each waited for a worker is the route's `run started` line.",
            f"The scheduled runs at the end: {by_status}.",
        ],
        sampler=sampler,
        runs=sum(call.ok for call in sends),
    )


async def flood(
    bench: Bench,
    *,
    users: int,
    duration: float,
    rate: float,
    think: tuple[float, float],
    shape: ReplyShape,
    seed: int,
) -> Outcome:
    """`users` people use the app as in `steady` for `duration` seconds while one more user's script asks for its chat
    `rate` times a second whatever the answers, as a runaway client does: what one client's flood costs the others.

    The people's routes are their own lines in the report; the script's is `FLOODED_SESSION`, where a 429 is an answer.
    """
    loop = asyncio.get_running_loop()
    people = [bench.user() for _ in range(users)]
    flooder = bench.user()
    [target] = await new_chats(bench.recorder, [flooder])  # TS: const [target] = ...: exactly one, or it raises
    bench.recorder.phase = "load"
    async with bench.measure() as sampler, asyncio.TaskGroup() as group:
        until = loop.time() + duration
        ramp = min(10.0, duration / 4)
        visits = [
            group.create_task(visit(person, random.Random(seed + i), until, ramp, think, shape, []))
            for i, person in enumerate(people)
        ]
        group.create_task(flood_until(flooder, target, rate, until))
    replies = sum(task.result() for task in visits)
    flooded = [call for call in bench.recorder.of("load") if call.route == FLOODED_SESSION]
    # TS: Counter tallies the statuses, like a Map<number, number> of counts.
    statuses = Counter(call.status for call in flooded)
    answers = ", ".join(f"{count:,} {status or 'no answer'}" for status, count in statuses.most_common())
    return Outcome(
        title=(
            f"flood: {users} {bench.people} for {duration:.0f} s while one more asks for a chat {rate:g} times a second"
        ),
        notes=[
            f"The people read {replies} replies to the end ({replies / duration:.1f} a second).",
            f"The flooder asked {len(flooded):,} times ({len(flooded) / duration:,.0f} a second); its answers by "
            f"status: {answers or 'none'}.",
        ],
        sampler=sampler,
        runs=replies,
    )


async def flood_until(user: Api, chat: str, rate: float, until: float) -> None:
    """Ask for `chat` `rate` times a second until `until`, at most `FLOOD_IN_FLIGHT` at once, never waiting out a 429's
    `Retry-After`."""
    loop = asyncio.get_running_loop()
    gate = asyncio.Semaphore(FLOOD_IN_FLIGHT)

    async def ask() -> None:
        """One request, its place in flight given back when it is answered."""
        try:
            await user.get_chat(chat, route=FLOODED_SESSION, fine={429})
        finally:
            gate.release()

    async with asyncio.TaskGroup() as group:
        due = loop.time()
        while due < until:
            await gate.acquire()
            group.create_task(ask())
            # A flooder held back by `FLOOD_IN_FLIGHT` goes on from now, rather than catching up in one burst.
            due = max(due + 1 / rate, loop.time())
            await asyncio.sleep(due - loop.time())


async def until_fired(database_url: str, schedules: int) -> None:
    """Wait until the scheduler has settled a fire for each of the `schedules` schedules; `ScenarioError` if it is
    still at it after `FIRED_WITHIN_SECONDS`."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + FIRED_WITHIN_SECONDS
    while True:
        outcomes, _ = await fire_counts(database_url)
        settled = outcomes.total() - outcomes["firing"]
        if settled >= schedules:
            return
        if loop.time() > deadline:
            raise ScenarioError(f"the scheduler fired {settled} of {schedules} schedules in {FIRED_WITHIN_SECONDS} s")
        await asyncio.sleep(0.25)


async def keep_prompting(
    user: Api, chat: str, rng: random.Random, until: float, think: tuple[float, float], shape: ReplyShape
) -> None:
    """Send a prompt on `chat`, read the reply to its end, think, and again, until `until`."""
    loop = asyncio.get_running_loop()
    while True:
        await asyncio.sleep(rng.uniform(*think))
        if loop.time() >= until:
            return
        call = await user.send(chat, prompt(shape), timeout=PERSON_WAIT_SECONDS)
        if call.error is not None:
            # Stopped, as its person would once tired of waiting, so the chat can take the next prompt.
            await user.stop(chat)


async def long_chat(bench: Bench, *, messages: int, images: int, opens: int) -> Outcome:
    """One chat of `messages` messages, opened `opens` times one after another as the chat page opens it.

    Each open loads what the page loads (the chat, its newest page of messages, undo points and tasks), then follows
    the chat's stream from the newest message, as the page attaches to a run going. The chat is the one local user's on
    a no-login API, a fresh user's otherwise; its transcript is written straight into the database.
    """
    user = bench.user()
    chat = await user.create_chat(MODEL)
    if chat is None:
        raise ScenarioError(f"couldn't make the chat: {error_summary(bench.recorder.calls)}")
    await seed_transcript(bench.database_url, chat, messages=messages, images=images)
    bench.recorder.phase = "load"
    async with bench.measure() as sampler:
        before = sampler.cpu_seconds("api")
        for _ in range(opens):
            newest = await user.load_chat(chat)
            await user.follow(chat, after=newest)
        after = sampler.cpu_seconds("api")
    title = f"long-chat: a chat of {messages:,} messages with {images} pictures, opened {opens} times"
    notes = [f"Chat {chat}."]
    if before is not None and after is not None:
        notes.append(f"The API used {(after - before) / opens * 1000:.0f} ms of CPU per open (loading and following).")
    return Outcome(title, notes, sampler, runs=None)


async def big_downloads(bench: Bench, *, downloads: int, size_mb: int) -> Outcome:
    """`downloads` downloads at the same moment of one `size_mb` MB file in a chat's workspace, each read to its end.

    The file is written straight into the chat's workspace folder (the local workspace backend), as the agent's tools
    would; the downloads are the files panel's Download button, all one user's.
    """
    if bench.data_dir is None:
        raise ScenarioError("big-downloads writes its file into the API's data folder, so it needs an API it starts")
    user = bench.user()
    chat = await user.create_chat(MODEL)
    if chat is None:
        raise ScenarioError(f"couldn't make the chat: {error_summary(bench.recorder.calls)}")
    # Random bytes, so nothing on the way can shrink them.
    await asyncio.to_thread(write_random_file, bench.data_dir / "workspaces" / chat / BIG_FILE, size_mb * MIB)
    go = asyncio.Event()

    async def download() -> Call:
        """Wait at the line, then download the file."""
        await go.wait()
        return await user.download(chat, BIG_FILE)

    bench.recorder.phase = "load"
    async with bench.measure() as sampler:
        # TS: like Promise.all over the tasks it starts, but it also cancels the others if one throws.
        async with asyncio.TaskGroup() as group:
            tasks = [group.create_task(download()) for _ in range(downloads)]
            go.set()
    calls = [task.result() for task in tasks]
    whole = sum(1 for call in calls if call.ok and call.size == size_mb * MIB)
    # TS: Counter counts each value, like a reduce into { [status]: count }.
    statuses = Counter(call.status for call in calls if call.status is not None)
    title = f"big-downloads: {downloads} downloads at once of a {size_mb} MB workspace file"
    answers = ", ".join(f"{count} × {status}" for status, count in sorted(statuses.items()))
    notes = [f"{whole} of {downloads} got the whole file; answers by status: {answers or 'none'}."]
    memory = gauge(sampler.samples, "api.mem_mb")
    if memory.peak is not None and memory.baseline is not None:
        notes.append(f"The API's memory peaked at {memory.peak:,.0f} MB, from {memory.baseline:,.0f} MB before.")
    return Outcome(title, notes, sampler, runs=None)


def write_random_file(path: Path, size: int) -> None:
    """Write `size` random bytes to `path`, a MiB at a time, making its folder."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("wb") as file:  # TS: `with` closes the file when the block ends, like `using`
        for start in range(0, size, MIB):
            file.write(os.urandom(min(MIB, size - start)))


async def terminal_reload(bench: Bench, *, reloads: int) -> Outcome:
    """A terminal opened on the first API server, then its page reloaded `reloads` times, each reload on the next
    server in turn, as a load balancer without sticky sessions spreads them.

    A reload works when it gets the same shell back: attached, its earlier output replayed from the start (a reloaded
    page has none), and a command answered by the same shell process.
    """
    # The same person on each server: the first opens the terminal, the reloads take turns from the second.
    user = bench.user().on(bench.http)
    users = [user.on(http) for http in bench.https or (bench.http,)]
    sockets = [socket_url(url) for url in bench.apis]
    chat = await user.create_chat(MODEL)
    granted = await user.terminal_ticket(chat, {"cols": 80, "rows": 24}) if chat else None
    if chat is None or granted is None or granted.get("status") != "ready":
        raise ScenarioError(f"couldn't get a terminal ({granted}): {error_summary(bench.recorder.calls)}")
    terminal_id: str = granted["terminal_id"]
    opened = bench.recorder.begin(OPEN_TERMINAL)
    output = await shell_answer(sockets[0], granted["ticket"], b"echo PID=$$\n", SHELL_PID, opened)
    found = SHELL_PID.search(output or b"")
    if found is None:
        raise ScenarioError(f"the new shell didn't answer: {opened.error} {opened.detail}")
    pid = found.group(1).decode()
    bench.recorder.phase = "load"
    async with bench.measure() as sampler:
        for reload in range(reloads):
            server = (reload + 1) % len(users)
            await reload_terminal(users[server], sockets[server], chat, terminal_id, pid, reload)
    same = sum(call.ok for call in bench.recorder.of("load") if call.route == RELOAD_TERMINAL)
    return Outcome(
        title=f"terminal-reload: a terminal's page reloaded {reloads} times across {len(bench.apis)} API servers",
        notes=[f"{same} of {reloads} reloads got the same shell back."],
        sampler=sampler,
        runs=None,
    )


async def reload_terminal(user: Api, socket: str, chat: str, terminal_id: str, pid: str, reload: int) -> Call:
    """One page reload: a ticket to resume the terminal from byte 0, then the socket, until the shell answers."""
    resume = {"cols": 80, "rows": 24, "resume": {"terminal_id": terminal_id, "cursor": 0}}
    granted = await user.terminal_ticket(chat, resume)
    call = user.recorder.begin(RELOAD_TERMINAL)
    if granted is None or granted.get("status") != "ready":
        call.fail("no ticket", str(granted))
        return call
    answer = re.compile(rf"again-{reload}-(\d+)".encode())
    output = await shell_answer(socket, granted["ticket"], f"echo again-{reload}-$$\n".encode(), answer, call)
    if output is None:
        return call
    found = answer.search(output)
    if found is None or found.group(1).decode() != pid:
        call.fail("another shell", f"shell {found.group(1).decode() if found else '?'} answered, not {pid}")
    elif f"PID={pid}".encode() not in output:
        call.fail("no replay", "the shell's earlier output wasn't replayed")
    return call


async def shell_answer(socket: str, ticket: str, command: bytes, answer: re.Pattern[bytes], call: Call) -> bytes | None:
    """Open the terminal socket with `ticket`, type `command` once attached, and read until `answer` shows in the
    output; all the output by then, or None with `call` failed."""
    protocol, ticket_prefix = TERMINAL_PROTOCOLS
    # TS: `Subprotocol` is a branded string type: the call only marks the strings as subprotocol names.
    offered = [Subprotocol(protocol), Subprotocol(ticket_prefix + ticket)]
    output = b""
    typed = False
    try:
        async with asyncio.timeout(TERMINAL_SECONDS):
            async with connect(socket, subprotocols=offered) as ws:
                call.mark("response")  # the upgrade was answered
                # TS: `async for` over the socket is `for await (const frame of ws)`: frames until it closes.
                async for frame in ws:
                    if isinstance(frame, bytes):
                        output += frame
                        if typed and answer.search(output):
                            call.mark("shell_answered")
                            return output
                        continue
                    message = json.loads(frame)
                    if message["type"] == "ready":
                        call.mark("socket_ready")
                        await ws.send(command)
                        typed = True
                    elif message["type"] == "end":
                        call.fail(f"ended: {message['reason']}", message["message"])
                        return None
    except TimeoutError:
        call.fail("timeout", f"no answer within {TERMINAL_SECONDS:.0f} s")
        return None
    except (OSError, WebSocketException) as exc:
        call.fail(type(exc).__name__, str(exc))
        return None
    call.fail("closed", "the socket closed before the shell answered")
    return None


def socket_url(api: str) -> str:
    """The terminal socket's address on the API at `api` (`http://host:port`)."""
    return "ws" + api.removeprefix("http") + "/terminal/connect"


class Sidebar:
    """A person's sidebar, kept as `useSessionList` and `useSessionStatus` keep it (ADR-076): the list's first page
    once, then the status every 30 s, every 3 s while a chat runs, and the first page again whenever the status's
    list version moves."""

    def __init__(self, user: Api) -> None:
        """`user`'s sidebar, not fetched yet."""
        self.user = user
        self.wake = asyncio.Event()

    def refresh(self) -> None:
        """Ask for the status now, as the web app's invalidation of it does."""
        self.wake.set()

    def follow(self, kind: str) -> None:
        """Refresh once a sent prompt's run is queued, as the chat does on its stream's first event."""
        if kind == "run_queued":
            self.refresh()

    async def poll(self, until: float) -> None:
        """Load the list's first page, then ask for the status until `until`: 3 s after the last answer while a chat
        runs, 30 s otherwise, or at once on refresh."""
        loop = asyncio.get_running_loop()
        await self.user.list_chats()
        version: str | None = None
        running = False
        while loop.time() < until:
            self.wake.clear()
            status = await self.user.chat_status()
            if status is not None:
                running = bool(status.get("running"))
                moved = version is not None and status.get("list_version") != version
                # A first page that failed leaves the version where it was, so the next answer tries again.
                if not moved or await self.user.list_chats() is not None:
                    version = status.get("list_version")
            wait = RUNNING_POLL_SECONDS if running else IDLE_POLL_SECONDS
            # TS: like try { ... } catch (e) { if (!(e instanceof TimeoutError)) throw e }: waking up is optional.
            with contextlib.suppress(TimeoutError):
                async with asyncio.timeout_at(min(loop.time() + wait, until)):
                    await self.wake.wait()


async def new_chats(recorder: Recorder, users: list[Api]) -> list[str]:
    """One chat on the load-test model per user, made a few at a time; `ScenarioError` if any can't be made."""
    made = await at_most(SETUP_AT_ONCE, [partial(user.create_chat, MODEL) for user in users])
    chats = [chat for chat in made if chat is not None]
    if len(chats) < len(users):
        failed = [call for call in recorder.of("setup") if not call.ok]
        raise ScenarioError(
            f"{len(users) - len(chats)} of {len(users)} chats couldn't be made: {error_summary(failed)}."
        )
    return chats


# TS: `at_most[T]` is a generic function, like `async function atMost<T>(...)`.
async def at_most[T](limit: int, jobs: Iterable[Callable[[], Awaitable[T]]]) -> list[T]:
    """Run the jobs, at most `limit` at a time; their results in order."""
    gate = asyncio.Semaphore(limit)

    async def run(job: Callable[[], Awaitable[T]]) -> T:
        """One job, once the gate lets it through."""
        async with gate:
            return await job()

    async with asyncio.TaskGroup() as group:
        tasks = [group.create_task(run(job)) for job in jobs]
    return [task.result() for task in tasks]
