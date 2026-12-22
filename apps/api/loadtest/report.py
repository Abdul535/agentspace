"""What a load test measured and how it is summed up: timed calls, server samples, percentiles and the report."""

import math
import re
import time
from collections import Counter
from collections.abc import Iterable, Sequence
from dataclasses import asdict, dataclass, field
from typing import Any


def percentile(values: Sequence[float], q: float) -> float | None:
    """The `q`-th percentile (0 to 100) of `values`, interpolated between the closest ranks; None when empty."""
    if not values:
        return None
    ordered = sorted(values)
    # numpy's default "linear" method, so numbers match other tools: rank 94.05 is 5% from the 95th value to the 96th.
    rank = (len(ordered) - 1) * q / 100
    low, high = math.floor(rank), math.ceil(rank)  # TS: const [low, high] = [Math.floor(rank), Math.ceil(rank)]
    return ordered[low] + (ordered[high] - ordered[low]) * (rank - low)


# TS: @dataclass writes the constructor from the fields; `field(default_factory=dict)` gives each instance its own {}.
@dataclass
class Call:
    """One HTTP request a simulated user made: when each milestone came, and how it failed if it did."""

    route: str
    """The route's template, such as `POST /sessions/{id}/messages`, so calls to different chats group together."""
    phase: str = "load"
    """`setup`, `load` or `cleanup`: only the load phase is reported as the scenario's numbers."""
    started: float = field(default_factory=time.monotonic)
    marks: dict[str, float] = field(default_factory=dict)
    """Seconds from the start to each milestone: `response` (the status line), `first_event`, `agent_end`..."""
    error: str | None = None
    """How it failed, as a short kind (`http 500`, `ReadTimeout`, `stream cut`); None when it worked."""
    detail: str = ""
    """The start of what the failure said, shown once per kind in the report."""
    size: int | None = None
    """The answer's body in bytes, for a plain (not streamed) answer; None for a stream or no answer."""
    status: int | None = None
    """The answer's HTTP status, such as 429 for a request the rate limit refused; None when none came."""

    @property
    def ok(self) -> bool:
        """Whether it worked."""
        return self.error is None

    def mark(self, name: str) -> None:
        """Note that milestone `name` happened now; only the first time counts."""
        self.marks.setdefault(name, time.monotonic() - self.started)

    def fail(self, kind: str, detail: str = "") -> None:
        """Record why it failed; the first reason wins, since later ones are usually its echo."""
        if self.error is None:
            self.error = kind
            self.detail = " ".join(detail.split())[:200]


class Recorder:
    """Every call the simulated users made, each tagged with the phase it was made in."""

    def __init__(self) -> None:
        """No calls yet, in the setup phase."""
        self.calls: list[Call] = []
        self.phase = "setup"
        """The phase new calls belong to; a scenario moves it to `load`, then `cleanup`."""

    def begin(self, route: str) -> Call:
        """A new call to `route`, started now."""
        call = Call(route, phase=self.phase)
        self.calls.append(call)
        return call

    def of(self, phase: str) -> list[Call]:
        """The calls made in `phase`."""
        return [call for call in self.calls if call.phase == phase]


@dataclass(frozen=True)  # TS: frozen=True makes instances read-only, like Readonly<T>
class Spread:
    """How a set of durations (seconds) spreads out."""

    count: int
    p50: float | None
    p95: float | None
    p99: float | None
    max: float | None


def spread(values: Sequence[float]) -> Spread:
    """The percentiles the report shows, of `values`."""
    return Spread(
        count=len(values),
        p50=percentile(values, 50),
        p95=percentile(values, 95),
        p99=percentile(values, 99),
        max=max(values, default=None),
    )


@dataclass(frozen=True)
class RouteStats:
    """One route's calls summed up."""

    route: str
    count: int
    ok: int
    errors: dict[str, int]
    """How many failed, by kind, most common first."""
    examples: dict[str, str]
    """What the first failure of each kind said."""
    marks: dict[str, Spread]
    """Each milestone's timing over the calls that reached it. `response` is the latency: a call that failed after an
    answer (a 500 after 10 s) counts, since its user waited that long; one that never got an answer doesn't."""
    size: float | None = None
    """The mean size of its answers in bytes (a stream's: the data its events carried); None when none had one."""


def route_stats(calls: Iterable[Call]) -> list[RouteStats]:
    """The calls summed up per route, in the order each route was first called."""
    by_route: dict[str, list[Call]] = {}
    for call in calls:
        by_route.setdefault(call.route, []).append(call)
    return [_route(route, group) for route, group in by_route.items()]


def _route(route: str, calls: list[Call]) -> RouteStats:
    """One route's numbers."""
    # TS: Counter is a Map<string, number> of tallies; most_common() sorts it by count, highest first.
    errors = Counter(call.error for call in calls if call.error is not None)
    examples: dict[str, str] = {}
    for call in calls:
        if call.error is not None:
            examples.setdefault(call.error, call.detail)
    names = dict.fromkeys(name for call in calls for name in call.marks)  # TS: [...new Set(names)], order kept
    sizes = [call.size for call in calls if call.size is not None]
    return RouteStats(
        route=route,
        count=len(calls),
        ok=sum(call.ok for call in calls),
        errors=dict(errors.most_common()),
        examples=examples,
        marks={name: spread([call.marks[name] for call in calls if name in call.marks]) for name in names},
        size=sum(sizes) / len(sizes) if sizes else None,
    )


@dataclass(frozen=True)
class ServerSample:
    """The server-side numbers read at one moment (`sampler.py`), by name, such as `pg.in_use` or `api.cpu`."""

    at: float
    """Seconds since sampling started; the first sample, taken before the load, is the baseline."""
    values: dict[str, float]
    """A number left out was unreadable then (a process that had exited)."""


@dataclass(frozen=True)
class Gauge:
    """A level over the load: what it was before, its highest and its average."""

    baseline: float | None
    peak: float | None
    mean: float | None


def gauge(samples: Sequence[ServerSample], name: str) -> Gauge:
    """The level `name` over the samples that have it; all None when none do."""
    values = [sample.values[name] for sample in samples if name in sample.values]
    if not values:
        return Gauge(None, None, None)
    return Gauge(baseline=values[0], peak=max(values), mean=sum(values) / len(values))


@dataclass(frozen=True)
class Rate:
    """A counter over the load: how much it grew and its fastest growth between two samples."""

    total: float
    peak_per_second: float


def counter(samples: Sequence[ServerSample], name: str, *, own_per_sample: float = 0) -> Rate:
    """How counter `name` grew, less `own_per_sample` for each interval: what the sampler itself added to it."""
    points = [(sample.at, sample.values[name]) for sample in samples if name in sample.values]
    # TS: zip(points, points[1:]) pairs each point with the next, like points.slice(1).map((b, i) => [points[i], b]).
    steps = [(b_at - a_at, b - a - own_per_sample) for (a_at, a), (b_at, b) in zip(points, points[1:], strict=False)]
    return Rate(
        total=sum(grown for _, grown in steps),
        peak_per_second=max((grown / seconds for seconds, grown in steps if seconds > 0), default=0.0),
    )


def error_summary(calls: Iterable[Call]) -> str:
    """The failures among `calls` by kind, most first, such as `http 500 ×3, stream cut ×1`; empty when none failed."""
    tally = Counter(call.error for call in calls if call.error is not None)
    return ", ".join(f"{kind} ×{count}" for kind, count in tally.most_common())


# A traceback's last line, such as `redis.exceptions.MaxConnectionsError: Too many connections`, at the start of the
# line or after an exception group's `| `; the indented lines before it are the traceback's frames.
EXCEPTION_LINE = re.compile(r"^(?: *\| )?(?P<kind>[A-Za-z_][\w.]*)(?:: (?P<message>.*))?$")


@dataclass(frozen=True)
class LoggedError:
    """One kind of exception a server process logged during the load: the cause behind the client's errors."""

    process: str
    kind: str
    count: int
    example: str
    """What the first one said."""


def logged_errors(process: str, log: str) -> list[LoggedError]:
    """The exceptions in a server's `log`, by kind, most first, each traceback counted by its last line."""
    tally: Counter[str] = Counter()
    examples: dict[str, str] = {}
    previous = ""
    for line in log.splitlines():
        found = EXCEPTION_LINE.match(line)
        after_frames = previous.startswith((" ", "|"))
        previous = line
        if found is None or not after_frames:
            continue
        kind = found["kind"]
        # `INFO:` and `ERROR:` start uvicorn's own lines; a group is counted by the exceptions inside it.
        if kind.isupper() or kind.endswith("ExceptionGroup"):
            continue
        tally[kind] += 1
        examples.setdefault(kind, " ".join((found["message"] or "").split())[:200])
    return [LoggedError(process, kind, count, examples[kind]) for kind, count in tally.most_common()]


# The milestones a route's row is followed by, in the order a run reaches them, as the report names them.
MILESTONES = {
    "first_event": "first event",
    "run_queued": "run queued",
    "agent_start": "run started (a worker took it)",
    "first_text": "first piece of the reply",
    "agent_end": "run ended",
    "socket_ready": "terminal attached (`ready`)",
    "shell_answered": "the shell answered",
}


@dataclass(frozen=True)
class Report:
    """Everything one scenario run measured, as text for people and JSON for comparing runs."""

    scenario: str
    title: str
    settings: dict[str, object]
    """What ran: the scenario's sizes, the servers' settings and the code version."""
    notes: list[str]
    """The scenario's own findings, in a sentence each."""
    routes: list[RouteStats]
    """The load phase's calls per route."""
    other_phases: dict[str, str]
    """Failures while setting up or cleaning up, by phase; a scenario whose setup fails measures nothing."""
    samples: list[ServerSample]
    commands: dict[str, int]
    """Redis commands run during the load, by command, most first."""
    processes: list[str]
    """The labels of the server processes that were sampled (`api`, `worker`)."""
    database: str
    max_connections: int | None
    runs: int | None
    """Runs that went from prompt to end during the load, to give Redis commands per run; None when not meaningful."""
    logged: list[LoggedError]
    """The exceptions the servers logged during the load, the causes behind the errors above."""

    @property
    def failed(self) -> int:
        """How many load-phase calls failed."""
        return sum(route.count - route.ok for route in self.routes)

    def text(self) -> str:
        """The report as people read it."""
        settings = ", ".join(f"{key} {value}" for key, value in self.settings.items())
        lines = [self.title, f"  ({settings})", "", *self.notes, "", *route_lines(self.routes)]
        for phase, summary in self.other_phases.items():
            lines.append(f"  Failed while {phase}: {summary}")
        lines += ["", "Server, at the peak of the load (and before it):", *self._server_lines()]
        if self.logged:
            lines += ["", "Exceptions the servers logged during the load (their logs are in the run's folder):"]
            for error in self.logged:
                example = f" ({error.example})" if error.example else ""
                lines.append(f"  {error.process}: {error.kind} ×{error.count:,}{example}")
        return "\n".join(lines) + "\n"

    def _server_lines(self) -> list[str]:
        """The sampled numbers, one line per source."""
        samples = self.samples

        def peak(name: str, *, before: bool = False, unit: str = "") -> str:
            """A gauge's peak, with its baseline when asked; `?` when it was never read."""
            level = gauge(samples, name)
            if level.peak is None:
                return "?"
            text = f"{level.peak:,.0f}{unit}"
            return f"{text} ({level.baseline:,.0f})" if before and level.baseline is not None else text

        lines = [
            f"  Postgres {self.database}: {peak('pg.total', before=True)} connections, {peak('pg.in_use')} in use, "
            f"{peak('pg.idle_in_transaction')} idle in a transaction, {peak('pg.waiting_on_lock')} waiting on a lock",
            f"  Postgres server: {peak('pg.server_total', before=True)} of {self.max_connections or '?'} connections",
        ]
        for label in self.processes:
            cpu = gauge(samples, f"{label}.cpu")
            average = f", {cpu.mean:.0f}% on average" if cpu.mean is not None else ""
            lines.append(
                f"  {label} process: {peak(f'{label}.pg')} Postgres and {peak(f'{label}.redis')} Redis connections; "
                f"CPU {peak(f'{label}.cpu', unit='%')} at peak{average}; memory {peak(f'{label}.mem_mb', unit=' MB')}"
            )
        if len(self.processes) > 1:
            # Summed per sample, then the peak: what the connection budget counts at one moment (ADR-081).
            lines.append(f"  all {len(self.processes)} processes: {peak('servers.pg')} Postgres connections at once")
        commands = sum(self.commands.values())
        per_run = f", about {commands / self.runs:,.0f} per run" if self.runs else ""
        fastest = counter(samples, "redis.commands", own_per_sample=1).peak_per_second
        refused = counter(samples, "redis.rejected").total
        lines += [
            f"  Redis: {peak('redis.clients', before=True)} clients, {peak('redis.blocked')} blocked waiting, "
            f"{refused:,.0f} connections refused",
            f"    {commands:,} commands, {fastest:,.0f} a second at the fastest{per_run}",
        ]
        if self.commands:
            top = ", ".join(f"{name} {count:,}" for name, count in list(self.commands.items())[:8])
            lines.append(f"    by command: {top}")
        client = gauge(samples, "client.cpu")
        if client.peak is not None and client.mean is not None:
            busy = " (near 100%: the load tester itself was the bottleneck)" if client.peak > 90 else ""
            lines.append(f"  load tester: CPU {client.peak:.0f}% at peak, {client.mean:.0f}% on average{busy}")
        return lines

    def json(self) -> dict[str, Any]:
        """The report as JSON-ready data, samples included, for comparing runs or plotting."""
        return asdict(self) | {"failed": self.failed}


def route_lines(routes: list[RouteStats]) -> list[str]:
    """The per-route table: latency to the answer and its mean size, then each milestone a run reached, then the
    errors."""
    header = f"  {'route':<40}{'calls':>7}{'ok':>7}{'p50':>10}{'p95':>10}{'p99':>10}{'max':>10}{'size':>11}"
    lines = [
        "Latency is the time to the answer's status line (a stream's opening); milestones are times since the request;",
        "size is the mean body of an answer (a stream's: the data its events carried).",
        header,
    ]
    for route in routes:
        lines.append(row(route.route, f"{route.count:,}", f"{route.ok:,}", route.marks.get("response"), route.size))
        for name, label in MILESTONES.items():
            if name in route.marks:
                lines.append(row(f"  {label}", "", "", route.marks[name]))
    for route in routes:
        for kind, count in route.errors.items():
            example = route.examples.get(kind, "")
            lines.append(f"  {route.route}: {kind} ×{count:,}" + (f" ({example})" if example else ""))
    return lines


def row(name: str, count: str, ok: str, timing: Spread | None, size: float | None = None) -> str:
    """One line of the table."""
    cells = [timing.p50, timing.p95, timing.p99, timing.max] if timing is not None else [None] * 4
    sized = f"{size_text(size):>11}" if size is not None else ""
    return f"  {name:<40}{count:>7}{ok:>7}" + "".join(f"{duration(cell):>10}" for cell in cells) + sized


def size_text(size: float) -> str:
    """`312 B` under a kilobyte, `4.1 KB` under a megabyte, `1.25 MB` from one."""
    if size < 1000:
        return f"{size:.0f} B"
    return f"{size / 1000:.1f} KB" if size < 1_000_000 else f"{size / 1_000_000:.2f} MB"


def duration(seconds: float | None) -> str:
    """`12 ms` under a second, `1.23 s` from one; `-` when there's nothing to show."""
    if seconds is None:
        return "-"
    return f"{seconds * 1000:.0f} ms" if seconds < 1 else f"{seconds:.2f} s"
