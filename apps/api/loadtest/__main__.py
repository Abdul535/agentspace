"""`uv run python -m loadtest <scenario>` from `apps/api`: run one load-test scenario and report what it measured.

By default it starts its own API and run worker on a fresh database (`launch.py`) and signs a token for each simulated
user; `--api-url` runs against load-test servers you started yourself instead. See `README.md`.
"""

import argparse
import asyncio
import json
import re
import resource
import secrets
import signal
import subprocess
import sys
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import AsyncExitStack, asynccontextmanager
from datetime import datetime
from functools import partial
from pathlib import Path
from urllib.parse import urlsplit

import httpx

from agentspace.config import Settings
from loadtest.fake_model import LIMITS, ReplyShape
from loadtest.launch import API_DIR, OWNED, LaunchError, Servers, launch
from loadtest.report import Recorder, Report, error_summary, route_stats
from loadtest.sampler import Probe, Sampler
from loadtest.scenarios import (
    Bench,
    Outcome,
    ScenarioError,
    big_downloads,
    burst_send,
    flood,
    long_chat,
    open_streams,
    schedule_burst,
    steady,
    terminal_reload,
)

RUNS_DIR = Path(__file__).resolve().parent / ".runs"
"""Each run's folder: the servers' logs and the report as text and JSON. Ignored by git."""
LOCAL_HOSTS = {"127.0.0.1", "localhost", "::1"}
SECRET_NAME = re.compile(r"KEY|SECRET|TOKEN|PASSWORD")
"""Settings whose value the report leaves out."""
OPEN_FILES = 10_240
"""Open files (sockets) the load tester and its servers may have: every held stream is one on each side."""

type Scenario = Callable[[Bench], Awaitable[Outcome]]


def main() -> None:
    """The command: exit 0 when nothing failed, 1 when the load hit errors, 2 when the scenario couldn't run."""
    args = parse_args()
    try:
        # TS: like process.exit(await run(args)) at the top level of a script.
        sys.exit(asyncio.run(run(args)))
    except (KeyboardInterrupt, asyncio.CancelledError):
        # Ctrl-C or SIGTERM: the servers were stopped and the run's database deleted on the way out.
        print("Stopped before the end; no report.", file=sys.stderr)
        sys.exit(130)


def parse_args() -> argparse.Namespace:
    """The scenario and its sizes, from the command line."""
    servers = argparse.ArgumentParser(add_help=False)
    servers.add_argument(
        "--api-url",
        help="an API you started yourself (`loadtest.server`, no login: every simulated user is the one local user); "
        "default: start one with its own worker and database",
    )
    servers.add_argument("--api-pid", type=int, help="with --api-url: its process id, to sample its sockets and CPU")
    servers.add_argument(
        "--worker-slots",
        type=int,
        help="runs the worker takes at once; default: one per simulated user, so runs never wait for a free slot "
        "(schedule-burst: production's 8)",
    )
    servers.add_argument(
        "--env",
        action="append",
        default=[],
        metavar="KEY=VALUE",
        help="a setting for the servers, such as AGENTSPACE_DATABASE_POOL_SIZE=10; repeat for more",
    )
    servers.add_argument("--keep", action="store_true", help="keep the run's database and data folder afterwards")
    servers.add_argument("--sample-ms", type=int, default=250, help="how often to read the server numbers (250)")
    servers.add_argument(
        "--apis",
        type=int,
        help="API servers to start side by side, each simulated user on one of them in turn (1; terminal-reload: 2)",
    )
    servers.add_argument("--workers", type=int, default=1, help="run workers to start side by side (1)")

    parser = argparse.ArgumentParser(prog="python -m loadtest", description=__doc__)
    scenarios = parser.add_subparsers(dest="scenario", required=True, metavar="scenario")
    burst = scenarios.add_parser(
        "burst-send", parents=[servers], help="many prompts sent at the same moment (scaling item #1)"
    )
    burst.add_argument("--sends", type=int, default=10, help="prompts, each from its own user and chat (10)")
    # Short, big pieces as before: it measures queueing, not streaming.
    add_shape(burst, ReplyShape(pieces=10, piece_ms=20, piece_chars=20))
    streams = scenarios.add_parser(
        "open-streams", parents=[servers], help="many chat streams held open while runs start and stop (item #2)"
    )
    streams.add_argument("--streams", type=int, default=150, help="streams held open (150)")
    streams.add_argument("--chats", type=int, help="running chats they follow; default: one per stream")
    streams.add_argument("--hold", type=float, default=30, help="seconds the streams are held once all are open (30)")
    streams.add_argument("--ramp", type=float, default=5, help="seconds over which they open (5)")
    streams.add_argument(
        "--churn", type=int, default=2, help="other users starting a run and stopping it, over and over (2)"
    )
    steady_parser = scenarios.add_parser(
        "steady", parents=[servers], help="people using the app for a while: sidebar, chats, prompts, replies"
    )
    steady_parser.add_argument("--users", type=int, default=20, help="people using the app at once (20)")
    steady_parser.add_argument("--duration", type=float, default=60, help="seconds they use it for (60)")
    steady_parser.add_argument(
        "--think",
        type=float,
        nargs=2,
        default=[2.0, 6.0],
        metavar=("MIN", "MAX"),
        help="seconds each waits between a reply and the next prompt, picked at random between the two (2 6)",
    )
    steady_parser.add_argument("--seed", type=int, default=1, help="seeds their choices, so runs repeat (1)")
    steady_parser.add_argument(
        "--existing-chats",
        type=int,
        default=0,
        help="chats each person already has, made before the load, so their chat list is long (0)",
    )
    add_shape(steady_parser, ReplyShape())
    long = scenarios.add_parser(
        "long-chat", parents=[servers], help="one chat of thousands of messages, opened again and again (item #5)"
    )
    long.add_argument("--messages", type=int, default=5000, help="messages in the chat (5000)")
    long.add_argument("--images", type=int, default=20, help="prompts among them with a pasted picture (20)")
    long.add_argument("--opens", type=int, default=20, help="times the chat is opened, one after another (20)")
    terminal = scenarios.add_parser(
        "terminal-reload", parents=[servers], help="a terminal's page reloaded on each API server in turn (item #8)"
    )
    terminal.add_argument("--reloads", type=int, default=20, help="times the page is reloaded (20)")
    burst_schedules = scenarios.add_parser(
        "schedule-burst", parents=[servers], help="hundreds of schedules due at once while people type (item #10)"
    )
    burst_schedules.add_argument("--schedules", type=int, default=500, help="schedules due at once, one a user (500)")
    burst_schedules.add_argument("--users", type=int, default=4, help="people typing meanwhile (4)")
    burst_schedules.add_argument("--duration", type=float, default=60, help="seconds they type for (60)")
    burst_schedules.add_argument(
        "--think",
        type=float,
        nargs=2,
        default=[2.0, 6.0],
        metavar=("MIN", "MAX"),
        help="seconds each waits between a reply and the next prompt, picked at random between the two (2 6)",
    )
    burst_schedules.add_argument("--seed", type=int, default=1, help="seeds their choices, so runs repeat (1)")
    burst_schedules.add_argument(
        "--scheduled-seconds",
        type=int,
        default=20,
        help="how long each scheduled run's reply streams, a piece every half second (20)",
    )
    add_shape(burst_schedules, ReplyShape())
    flood_parser = scenarios.add_parser(
        "flood", parents=[servers], help="people using the app while one script floods a route (item #11)"
    )
    flood_parser.add_argument("--users", type=int, default=10, help="people using the app meanwhile (10)")
    flood_parser.add_argument("--duration", type=float, default=30, help="seconds the flood and the people last (30)")
    flood_parser.add_argument(
        "--rate", type=float, default=500, help="requests a second the flooder sends for its chat (500)"
    )
    flood_parser.add_argument(
        "--think",
        type=float,
        nargs=2,
        default=[2.0, 6.0],
        metavar=("MIN", "MAX"),
        help="seconds each person waits between a reply and the next prompt, picked at random between the two (2 6)",
    )
    flood_parser.add_argument("--seed", type=int, default=1, help="seeds their choices, so runs repeat (1)")
    add_shape(flood_parser, ReplyShape())
    downloads = scenarios.add_parser(
        "big-downloads", parents=[servers], help="a hundred downloads at once of one big workspace file (item #12)"
    )
    downloads.add_argument("--downloads", type=int, default=100, help="downloads at the same moment (100)")
    downloads.add_argument("--size-mb", type=int, default=25, help="the file's size in MiB (25, the download cap)")

    args = parser.parse_args()
    if args.apis is None:
        # The reloads take turns on the API servers, so that scenario needs two.
        args.apis = 2 if args.scenario == "terminal-reload" else 1
    check(parser, args)
    return args


def add_shape(parser: argparse.ArgumentParser, default: ReplyShape) -> None:
    """The reply-shape flags, with the scenario's default shape."""
    pieces, piece_ms, piece_chars = default.pieces, default.piece_ms, default.piece_chars
    parser.add_argument("--pieces", type=int, default=pieces, help=f"pieces in each reply ({pieces})")
    parser.add_argument("--piece-ms", type=int, default=piece_ms, help=f"milliseconds before each piece ({piece_ms})")
    parser.add_argument(
        "--piece-chars", type=int, default=piece_chars, help=f"characters in each piece ({piece_chars})"
    )


def check(parser: argparse.ArgumentParser, args: argparse.Namespace) -> None:
    """Stop with a usage error for a size out of range or flags that don't go together."""
    names = (
        "sends",
        "streams",
        "chats",
        "churn",
        "users",
        "messages",
        "images",
        "opens",
        "reloads",
        "apis",
        "workers",
        "schedules",
        "scheduled_seconds",
        "downloads",
        "size_mb",
    )
    sizes = {name: getattr(args, name, None) for name in names}
    for name, value in sizes.items():
        least = 0 if name in ("churn", "images") else 1
        if value is not None and value < least:
            parser.error(f"--{name} must be at least {least}")
    if args.scenario == "open-streams" and args.chats is not None and args.chats > args.streams:
        parser.error("--chats can't be more than --streams: each chat is followed by at least one stream")
    for name in ("pieces", "piece_ms", "piece_chars"):
        low, high = LIMITS[name]
        value = getattr(args, name, None)
        if value is not None and not low <= value <= high:
            parser.error(f"--{name.replace('_', '-')} must be from {low} to {high}")
    if args.scenario == "open-streams" and (args.hold <= 0 or args.ramp < 0):
        parser.error("--hold must be more than 0 and --ramp 0 or more")
    timed = args.scenario in ("steady", "schedule-burst", "flood")
    if timed and args.duration <= 0:
        parser.error("--duration must be more than 0")
    if timed and not 0 <= args.think[0] <= args.think[1]:
        parser.error("--think needs MIN <= MAX, both 0 or more")
    if args.scenario == "schedule-burst" and args.scheduled_seconds * 2 > LIMITS["pieces"][1]:
        parser.error(f"--scheduled-seconds must be at most {LIMITS['pieces'][1] // 2}")
    if args.scenario == "flood" and args.rate <= 0:
        parser.error("--rate must be more than 0")
    if args.scenario == "steady" and args.existing_chats < 0:
        parser.error("--existing-chats must be 0 or more")
    if args.sample_ms < 50:
        parser.error("--sample-ms must be at least 50")
    if args.api_url is None and args.api_pid is not None:
        parser.error("--api-pid goes with --api-url")
    if args.scenario == "terminal-reload" and args.api_url is not None:
        parser.error("terminal-reload starts its own API servers, to reload across them; not with --api-url")
    if args.scenario == "big-downloads" and args.api_url is not None:
        parser.error("big-downloads writes its file into the data folder of the API it starts; not with --api-url")
    starts_more = args.apis != 1 or args.workers != 1
    if args.api_url is not None and (args.worker_slots is not None or args.env or args.keep or starts_more):
        parser.error("--worker-slots, --env, --keep, --apis and --workers set up the servers it starts; not --api-url")
    if args.worker_slots is not None and args.worker_slots < 1:
        parser.error("--worker-slots must be at least 1")
    for item in args.env:
        key = item.partition("=")[0]
        if "=" not in item or not key.startswith("AGENTSPACE_"):
            parser.error(f"--env takes AGENTSPACE_NAME=VALUE, not {item!r}")
        if key in OWNED:
            hint = "; use --worker-slots" if key == "AGENTSPACE_WORKER_CONCURRENCY" else ""
            parser.error(f"--env can't set {key}: the load test sets it for each run{hint}")


async def run(args: argparse.Namespace) -> int:
    """Run the scenario against its servers, print the report and save it; the exit code."""
    raise_open_file_limit()
    # SIGTERM cancels the run like Ctrl-C does, so the servers it started are stopped and its database dropped.
    main_task = asyncio.current_task()
    if main_task is not None:
        asyncio.get_running_loop().add_signal_handler(signal.SIGTERM, main_task.cancel)
    # The servers' own settings (`apps/api/.env`, the environment): only their database and Redis servers are used.
    settings = Settings(_env_file=API_DIR / ".env")
    if problem := not_local(args.api_url, settings):  # TS: `:=` assigns and tests at once
        print(problem, file=sys.stderr)
        return 2
    # TS: `{now:%Y%m%d}` formats the date inside the template string, as date-fns' format(now, "yyyyMMdd") would.
    run_dir = RUNS_DIR / f"{datetime.now():%Y%m%d-%H%M%S}-{args.scenario}-{secrets.token_hex(2)}"
    run_dir.mkdir(parents=True)
    recorder = Recorder()
    try:
        # TS: `async with` is like `await using`; the stack closes everything entered into it, the last first.
        async with AsyncExitStack() as stack:
            servers = await stack.enter_async_context(start_servers(args, settings, run_dir))
            timeout = httpx.Timeout(10, read=60, pool=None)
            limits = httpx.Limits(max_connections=None, max_keepalive_connections=None)
            # One client per API server, the first one's first: each simulated user calls one of them.
            https = [
                await stack.enter_async_context(httpx.AsyncClient(base_url=url, timeout=timeout, limits=limits))
                for url in servers.apis
            ]
            probe = Probe(
                servers.database_url, servers.redis_url, servers.processes, servers.logs, pooler_port(args, settings)
            )
            # TS: partial(Sampler, probe, every) is `() => new Sampler(probe, every)`: a new sampler on each call.
            measure = partial(Sampler, probe, args.sample_ms / 1000)
            bench = Bench(
                https[0],
                recorder,
                servers.signin,
                measure,
                servers.database_url,
                servers.apis,
                tuple(https),
                data_dir=servers.data_dir,
            )
            outcome = await scenario(args)(bench)
    except (LaunchError, ScenarioError) as exc:
        print(f"The scenario couldn't run: {exc}\nLogs: {run_dir}", file=sys.stderr)
        return 2
    report = build_report(args, settings, servers, recorder, outcome)
    text = report.text()
    (run_dir / "report.txt").write_text(text)
    (run_dir / "report.json").write_text(json.dumps(report.json(), indent=2))
    print(text)
    print(f"Saved with the servers' logs in {run_dir}")
    return 1 if report.failed or report.other_phases else 0


# TS: turns a generator into an `async with` resource: code before `yield` sets up, code after it cleans up.
@asynccontextmanager
async def start_servers(args: argparse.Namespace, settings: Settings, run_dir: Path) -> AsyncGenerator[Servers]:
    """This run's own API and worker, or the ones at `--api-url`."""
    if args.api_url is None:
        # TS: Object.fromEntries of [key, value] pairs; split("=", 1) keeps a later "=" in the value, unlike JS.
        extra_env = dict(item.split("=", 1) for item in args.env)
        if args.scenario == "terminal-reload":
            # The terminal needs local shells; `--env` can still turn them off, to see the refusal.
            extra_env = {"AGENTSPACE_ENABLE_BASH": "true", **extra_env}
        if args.scenario == "schedule-burst":
            # The worker's scheduler looks for due schedules every second instead of every 15, so the burst fires as
            # soon as it is seeded; `--env` can still set it.
            extra_env = {"AGENTSPACE_SCHEDULER_TICK_SECONDS": "1", **extra_env}
        async with launch(
            run_dir,
            settings,
            worker_slots=worker_slots(args),
            extra_env=extra_env,
            keep=args.keep,
            apis=args.apis,
            workers=args.workers,
        ) as servers:
            yield servers
        return
    processes = {"api": args.api_pid} if args.api_pid is not None else {}
    yield Servers(args.api_url, settings.database_url, settings.redis_url, processes, {}, signin=None)


def scenario(args: argparse.Namespace) -> Scenario:
    """The scenario the command line names, with its sizes."""
    match args.scenario:  # TS: like a switch on the value
        case "burst-send":
            return partial(burst_send, sends=args.sends, shape=shape_of(args))
        case "open-streams":
            chats = args.chats or args.streams
            return partial(
                open_streams, streams=args.streams, chats=chats, hold=args.hold, ramp=args.ramp, churn=args.churn
            )
        case "long-chat":
            return partial(long_chat, messages=args.messages, images=args.images, opens=args.opens)
        case "terminal-reload":
            return partial(terminal_reload, reloads=args.reloads)
        case "schedule-burst":
            return partial(
                schedule_burst,
                schedules=args.schedules,
                users=args.users,
                duration=args.duration,
                think=(args.think[0], args.think[1]),
                shape=shape_of(args),
                # A piece every half second, so a scheduled run holds its worker slot for `--scheduled-seconds`.
                scheduled=ReplyShape(pieces=args.scheduled_seconds * 2, piece_ms=500, piece_chars=20),
                seed=args.seed,
            )
        case "big-downloads":
            return partial(big_downloads, downloads=args.downloads, size_mb=args.size_mb)
        case "flood":
            return partial(
                flood,
                users=args.users,
                duration=args.duration,
                rate=args.rate,
                think=(args.think[0], args.think[1]),
                shape=shape_of(args),
                seed=args.seed,
            )
        case _:
            think = (args.think[0], args.think[1])
            return partial(
                steady,
                users=args.users,
                duration=args.duration,
                think=think,
                shape=shape_of(args),
                seed=args.seed,
                existing=args.existing_chats,
            )


def shape_of(args: argparse.Namespace) -> ReplyShape:
    """The reply shape the reply-shape flags ask for."""
    return ReplyShape(args.pieces, args.piece_ms, args.piece_chars)


def worker_slots(args: argparse.Namespace) -> int:
    """The worker's slots: `--worker-slots`, or one per simulated user who can have a run going at once (production's
    8 for `schedule-burst`)."""
    if args.worker_slots is not None:
        return args.worker_slots
    match args.scenario:
        case "burst-send":
            return args.sends
        case "open-streams":
            return (args.chats or args.streams) + args.churn
        case "long-chat" | "terminal-reload" | "big-downloads":
            return 1  # they start no runs
        case "schedule-burst":
            return 8  # production's (ADR-037 §9): far fewer than the burst, which is what it measures
        case _:
            return args.users


def pooler_port(args: argparse.Namespace, settings: Settings) -> int | None:
    """The transaction pooler port the servers' pools use (ADR-081): `--env`'s, else the settings'; None for none."""
    extra_env = dict(item.split("=", 1) for item in args.env)
    port = extra_env.get("AGENTSPACE_DATABASE_TRANSACTION_POOLER_PORT", "")
    # A value that isn't a number stops the servers at startup, with the settings' own error.
    return int(port) if port.isdigit() else settings.database_transaction_pooler_port


def build_report(
    args: argparse.Namespace, settings: Settings, servers: Servers, recorder: Recorder, outcome: Outcome
) -> Report:
    """The report of one scenario run."""
    load = recorder.of("load")
    sampler = outcome.sampler
    return Report(
        scenario=args.scenario,
        title=outcome.title,
        settings=run_settings(args, settings),
        notes=outcome.notes,
        routes=route_stats(load),
        other_phases={
            phase: summary for phase in ("setup", "cleanup") if (summary := error_summary(recorder.of(phase)))
        },
        samples=sampler.samples,
        commands=sampler.commands,
        processes=list(servers.processes),
        database=sampler.database,
        max_connections=sampler.max_connections,
        runs=outcome.runs,
        logged=sampler.logged,
    )


def run_settings(args: argparse.Namespace, settings: Settings) -> dict[str, object]:
    """What ran, for the report: the scenario's sizes, the code and the servers' settings that matter most."""
    skip = {"scenario", "api_url", "api_pid", "env", "keep", "sample_ms", "worker_slots"}
    # A whole-number float reads as `30`, not `30.0`. TS: a dict comprehension is Object.fromEntries(...map()).
    sizes: dict[str, object] = {
        name: f"{value:g}" if isinstance(value, float) else value
        for name, value in vars(args).items()
        if name not in skip
    }
    if args.scenario == "open-streams":
        sizes["chats"] = args.chats or args.streams
    if args.scenario in ("steady", "schedule-burst", "flood"):
        sizes["think"] = f"{args.think[0]:g}-{args.think[1]:g}"
    if args.api_url is not None:
        return {**sizes, "code": code_version(), "api": args.api_url}  # TS: { ...sizes, code: ..., api: ... }
    extra_env = dict(item.split("=", 1) for item in args.env)
    pool = int(extra_env.get("AGENTSPACE_DATABASE_POOL_SIZE", settings.database_pool_size))
    # The report is a file people share: a key or secret passed with --env shows only that it was set.
    shown = {
        key.removeprefix("AGENTSPACE_").lower(): "(set)" if SECRET_NAME.search(key) else value
        for key, value in extra_env.items()
    }
    return {
        **sizes,
        "code": code_version(),
        "db pool": f"{pool}+{pool} overflow",
        "worker slots": worker_slots(args),
        **shown,
    }


def code_version() -> str:
    """The commit the servers run, marked `-dirty` when the API's tracked files (`apps/api`) have changes on top."""
    git = ["git", "-C", str(API_DIR)]
    try:
        head = subprocess.run([*git, "rev-parse", "--short", "HEAD"], capture_output=True, text=True, timeout=10)
        status = [*git, "status", "--porcelain", "--untracked-files=no", "--", "."]
        changes = subprocess.run(status, capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        return "unknown"  # no git here, or it hung
    if head.returncode != 0:
        return "unknown"
    return head.stdout.strip() + ("-dirty" if changes.stdout.strip() else "")


def not_local(api_url: str | None, settings: Settings) -> str | None:
    """Why the run can't go ahead when the API, Postgres or Redis isn't on this machine; None when all are."""
    # The load test creates and drops databases and floods its servers: never point it at a hosted one by mistake.
    targets = {
        "--api-url": api_url,
        "AGENTSPACE_DATABASE_URL": settings.database_url,
        "AGENTSPACE_REDIS_URL": settings.redis_url,
    }
    for name, url in targets.items():
        host = urlsplit(url).hostname if url else None
        if url and host is not None and host not in LOCAL_HOSTS:
            return f"{name} points at {host}; the load test runs only against servers on this machine."
    return None


def raise_open_file_limit() -> None:
    """Raise this process's open-file limit (inherited by the servers it starts) to `OPEN_FILES` when it is lower."""
    # macOS shells default to 256 open files: a few hundred held streams would fail on the load tester's side.
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    wanted = OPEN_FILES if hard == resource.RLIM_INFINITY else min(OPEN_FILES, hard)
    if soft != resource.RLIM_INFINITY and soft < wanted:
        resource.setrlimit(resource.RLIMIT_NOFILE, (wanted, hard))


if __name__ == "__main__":
    main()
