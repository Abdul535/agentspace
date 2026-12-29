"""Runs eval trials (ADR-066 §2–§5): starts the eval API, then for each task signs a fresh user in, plays the steps,
waits for the chat to settle and runs each step's grader."""

import asyncio
import json
import os
import socket
import subprocess
import sys
import time
import uuid
from collections.abc import Callable, Generator
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Literal

import asyncpg
import httpx
from sqlalchemy.engine import make_url

from agentspace.agent.approval import Decision
from agentspace.config import Settings
from agentspace.evals import grade
from agentspace.evals.api import EvalApi, EvalApiError
from agentspace.evals.oracle import ORACLE_MODEL, OracleError, OracleScripts, read_script
from agentspace.evals.signin import SignIn
from agentspace.evals.task import Step, Task

API_DIR = Path(__file__).resolve().parents[3]
"""`apps/api`: where the eval API runs from, so it reads the same `.env` as `pnpm dev:api`."""
EVAL_DATABASE = "agentspace_evals"
"""The eval API's own database on the local Postgres, so trials never land in the shared dev data."""
SHARED_DATABASE = "postgres"
"""The dev database every checkout shares unless it ran `pnpm db:own` (`scripts/db.sh`)."""
QUIET_SECONDS = 5.0
"""How long a chat must have nothing running before its step counts as done (a finished run can start a task)."""
POLL_SECONDS = 1.0
GRADER_TIMEOUT_SECONDS = 120.0
SERVER_START_SECONDS = 120.0
"""The first start migrates a new database, which takes a while."""

type AgentKind = Literal["model", "oracle", "nop"]
type Outcome = Literal["passed", "failed", "errored"]


class TrialError(Exception):
    """Something other than the agent went wrong (the API, a grader, a timeout): the trial is errored, not failed."""


@dataclass
class StepResult:
    """How one step went."""

    name: str
    outcome: Outcome
    settled: str = ""
    """How the chat settled before grading: `quiet` or `waiting on <tool>`."""
    checks: dict[str, int] = field(default_factory=dict)
    error: str | None = None


@dataclass
class TrialResult:
    """How one task's trial went: passed only when every step passed."""

    task: str
    capability: str
    outcome: Outcome
    steps: list[StepResult]
    error: str | None = None
    cost_usd: float = 0.0
    seconds: float = 0.0


@dataclass(frozen=True)
class Agent:
    """Who answers in the chat: a real model, the oracle's script, or nobody (`nop`)."""

    kind: AgentKind
    model: str
    """The session's model id: the real one, or `eval/oracle`."""

    @property
    def label(self) -> str:
        """How the report names it."""
        return self.model if self.kind == "model" else self.kind


# --- The eval API -------------------------------------------------------------------------------------------------


@contextmanager
def eval_server(run_dir: Path, signin: SignIn, oracle_dir: Path, settings: Settings) -> Generator[str]:
    """Start the eval API (ADR-066 §2) and yield its URL; it is stopped when the block ends, also on Ctrl-C."""
    checkout_url = checkout_database_url(settings.database_url, API_DIR.parents[1] / ".worktree.env")
    name = eval_database(checkout_url)
    database_url = make_url(checkout_url).set(database=name)
    ensure_database(checkout_url, name)
    port = free_port()
    env = {
        **os.environ,
        "AGENTSPACE_DATABASE_URL": database_url.render_as_string(hide_password=False),
        # Its own keys in the shared Redis, so its queue and events never mix with the dev API's.
        "AGENTSPACE_REDIS_PREFIX": "agentspace-evals:",
        "AGENTSPACE_DATA_DIR": str(eval_data_dir(run_dir)),
        # The same skills as dev, which otherwise would come from the eval data folder.
        "AGENTSPACE_SKILLS_DIR": str((API_DIR / settings.resolved_skills_dir).resolve()),
        # The reflector would rewrite memories in the background, between a step and its grader, on the user's key.
        "AGENTSPACE_MEMORY_REFLECTOR_ENABLED": "false",
        # No web tools, whatever `.env` says: a trial never reaches the internet from our server, and tasks such as
        # `tools-truthful` check what the agent says about a tool it doesn't have.
        "AGENTSPACE_ENABLE_WEB_TOOLS": "false",
        "AGENTSPACE_EMBEDDED_WORKER": "true",
        # Tasks with a `[[group]]` (ADR-110) run whether or not dev has group chats on yet.
        "AGENTSPACE_GROUPS_ENABLED": "true",
        "AGENTSPACE_LOCAL_PREVIEW_ORIGIN": f"http://localhost:{port}",
        # The to-do MCP server (ADR-107), which the eval API serves itself.
        "AGENTSPACE_TODO_MCP_URL": f"http://127.0.0.1:{port}/todo-mcp/mcp",
        "AGENTSPACE_EVAL_PUBLIC_JWK": signin.public_jwk(),
        "AGENTSPACE_EVAL_ORACLE_DIR": str(oracle_dir),
    }
    command = [sys.executable, "-m", "uvicorn", "--factory", "agentspace.evals.server:create_eval_app"]
    log_path = run_dir / "server.log"
    with log_path.open("w") as log:
        process = subprocess.Popen(
            [*command, "--host", "127.0.0.1", "--port", str(port)],
            cwd=API_DIR,
            env=env,
            stdout=log,
            stderr=subprocess.STDOUT,
        )
        try:
            url = f"http://127.0.0.1:{port}"
            wait_until_healthy(url, process, log_path)
            yield url
        finally:
            process.terminate()
            try:
                process.wait(timeout=20)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()


def eval_data_dir(run_dir: Path) -> Path:
    """The eval API's data folder (its workspaces, skills, keys), shared by every run in the runs folder."""
    return run_dir.parent / "data"


def checkout_database_url(database_url: str, worktree_env: Path) -> str:
    """This checkout's database: `database_url`, or the one `pnpm db:own` wrote to `.worktree.env` when it isn't set.

    `uv run agentspace-evals` doesn't load `.worktree.env` as the `pnpm dev:*` scripts do.
    """
    if "AGENTSPACE_DATABASE_URL" in os.environ or not worktree_env.is_file():
        return database_url
    for line in worktree_env.read_text(encoding="utf-8").splitlines():
        # TS: removeprefix is like `line.startsWith(p) ? line.slice(p.length) : line`.
        value = line.strip().removeprefix("export ").strip()
        if value.startswith("AGENTSPACE_DATABASE_URL="):
            return value.split("=", 1)[1].strip().strip("'\"")
    return database_url


def eval_database(database_url: str) -> str:
    """The eval API's database: `agentspace_evals` for the shared dev database, `<own>_evals` for a checkout's own.

    A branch that adds a migration has its own database (`pnpm db:own`); its evals must not migrate the one every other
    checkout runs its evals on, or theirs stop starting ("Can't locate revision").
    """
    own = make_url(database_url).database
    return EVAL_DATABASE if own in (None, SHARED_DATABASE) else f"{own}_evals"[:63]


def ensure_database(admin_url: str, name: str) -> None:
    """Create database `name` on the server of `admin_url` if it isn't there; two runners at once are fine."""
    url = make_url(admin_url).set(drivername="postgresql")

    async def ensure() -> None:
        """Connect to the server's own database and create `name`."""
        try:
            connection = await asyncpg.connect(url.render_as_string(hide_password=False), timeout=10)
        except (OSError, asyncpg.PostgresError) as exc:
            raise TrialError(
                f"Can't reach Postgres at {url.host}:{url.port} ({exc}). Start it with `bash scripts/db.sh --server`."
            ) from exc
        try:
            if not await connection.fetchval("SELECT 1 FROM pg_database WHERE datname = $1", name):
                # A database name can't be a query parameter; `name` is our constant, never input.
                await connection.execute(f'CREATE DATABASE "{name}"')
        except asyncpg.DuplicateDatabaseError:
            pass  # another runner made it between our check and our create
        finally:
            await connection.close()

    asyncio.run(ensure())


def free_port() -> int:
    """A port nothing listens on right now."""
    # shortcut: another process could take it before uvicorn binds; the health wait then reports the log. Fine locally.
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def wait_until_healthy(url: str, process: subprocess.Popen[bytes], log_path: Path) -> None:
    """Return once `GET /health` answers; raise `TrialError` with the log's end if the server dies or never answers."""
    deadline = time.monotonic() + SERVER_START_SECONDS
    while time.monotonic() < deadline:
        if process.poll() is not None:
            raise TrialError(f"The eval API exited at startup. Its log ends:\n{tail(log_path)}")
        try:
            if httpx.get(f"{url}/health", timeout=2).status_code == 200:
                return
        except httpx.HTTPError:
            pass  # not listening yet
        time.sleep(0.5)
    raise TrialError(f"The eval API didn't answer within {SERVER_START_SECONDS:.0f}s. Its log ends:\n{tail(log_path)}")


def tail(path: Path, lines: int = 30) -> str:
    """The last lines of a log file."""
    return "\n".join(path.read_text(errors="replace").splitlines()[-lines:])


# --- One trial ----------------------------------------------------------------------------------------------------


@dataclass
class Trial:
    """What a trial needs from the run: the API, the sign-in, the oracle's queues and the model key."""

    api_url: str
    signin: SignIn
    scripts: OracleScripts
    openrouter_key: str | None
    workspaces_dir: Path | None = None
    """The eval API's session workspaces (`<data dir>/workspaces`), for seeding `setup/workspace`; None when its
    backend isn't `local`, where a task with setup files can't run."""
    clock: Callable[[], float] = time.monotonic
    sleep: Callable[[float], None] = time.sleep


def run_trial(task: Task, agent: Agent, trial: Trial, out: Path) -> TrialResult:
    """Run `task` once as a fresh user and grade each step; never raises for a problem inside the trial."""
    started = trial.clock()
    user_id = str(uuid.uuid4())
    api = EvalApi(trial.api_url, trial.signin.token(user_id))
    result = TrialResult(task=task.name, capability=task.capability, outcome="errored", steps=[])
    sessions: list[str] = []
    try:
        if agent.kind == "model":
            if not trial.openrouter_key:
                raise TrialError("Set OPENROUTER_API_KEY (in apps/api/.env) to run a model.")
            api.save_key("openrouter", trial.openrouter_key)
        for skill in task.skills:
            api.create_skill(skill.name, skill.description, skill.body)
        if task.todo_server:
            api.add_todo_server()
        session_id = new_chat(api, task, agent, sessions)
        seed_workspace(task, trial, session_id)
        for step in task.steps:
            if step.new_chat:
                session_id = new_chat(api, task, agent, sessions)
            # Saved while the chat is open: the agent hears of them with this step's message (ADR-100).
            for skill in step.skills:
                api.create_skill(skill.name, skill.description, skill.body)
            for memory in step.memories:
                api.set_memory(memory.content, memory.replaces)
            step_out = out / "steps" / step.name
            step_out.mkdir(parents=True, exist_ok=True)
            step_result = run_step(task, step, agent, trial, api, session_id, user_id, step_out)
            result.steps.append(step_result)
            if step_result.outcome != "passed":
                result.outcome = step_result.outcome
                result.error = step_result.error
                break
        else:
            # TS: a for-loop's `else` runs only when the loop wasn't left with `break`: every step passed.
            result.outcome = "passed"
    except (TrialError, EvalApiError, OracleError) as exc:
        result.outcome, result.error = "errored", str(exc)
    finally:
        for session_id in sessions:
            result.cost_usd = round(result.cost_usd + cost_of(api, session_id), 6)
            try:
                api.abort(session_id)  # nothing may keep running, or paying, after its trial
            except EvalApiError as exc:
                result.error = (result.error or "") + f" (and stopping the chat failed: {exc})"
        api.close()
        result.seconds = round(trial.clock() - started, 1)
    write_json(out / "result.json", asdict(result))
    return result


def new_chat(api: EvalApi, task: Task, agent: Agent, sessions: list[str]) -> str:
    """A new chat (or the task's group) for the trial's user, in the task's approval mode; its id is added to
    `sessions`."""
    title = f"eval: {task.name}"
    if task.group:
        ids = [api.create_agent(a.name, a.description, a.instructions, agent.model, a.tools) for a in task.group]
        session_id = api.create_group(ids, title)
    else:
        session_id = api.create_session(agent.model, title)
    sessions.append(session_id)
    api.set_approval_mode(session_id, task.approval_mode)
    return session_id


def seed_workspace(task: Task, trial: Trial, session_id: str) -> None:
    """Put the task's `setup/workspace` files in the chat's workspace folder, as if the user had made them."""
    if not task.workspace:
        return
    if trial.workspaces_dir is None:
        raise TrialError("This task seeds workspace files, which needs AGENTSPACE_WORKSPACE_BACKEND=local.")
    # shortcut: written to the eval API's disk, since the API has no upload route; a sandbox backend would need one.
    root = trial.workspaces_dir / session_id
    for path, data in task.workspace:
        target = root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)


def run_step(
    task: Task, step: Step, agent: Agent, trial: Trial, api: EvalApi, session_id: str, user_id: str, out: Path
) -> StepResult:
    """Act out one step (message, approval answer or a yes), wait for the chat to settle, then grade it."""
    answer: Decision | None = None
    if agent.kind == "oracle":
        if step.oracle is None:
            raise TrialError(f"Step '{step.name}' has no solution/oracle.json for the oracle to play.")
        trial.scripts.write(user_id, read_script(step.oracle))
    if agent.kind != "nop":
        waiting = api.session(session_id)["awaiting_approval"]
        if step.action == "yes":
            # A yes is Allow on the card when a call waits, else the typed message; later calls are allowed too.
            answer = "once"
            if not waiting:
                api.send(session_id, step.message or "")
        elif step.action is not None:
            answer = "once" if step.action == "allow" else "deny"
        elif step.message is not None:
            if waiting:
                # The user types instead of clicking Allow: that is no yes, so the waiting call is denied first.
                settle(api, session_id, task.timeout_sec, "deny", trial)
            api.send(session_id, step.message)
    # Nobody acts for `nop`, so nothing can start a run or a task: the first quiet look is final.
    quiet = 0.0 if agent.kind == "nop" else QUIET_SECONDS
    settled = settle(api, session_id, task.timeout_sec, answer, trial, quiet)
    # A model call that failed (no credits, an outage, a spent oracle script) says nothing about the agent.
    if (failure := failure_in(api, session_id)) is not None:
        raise TrialError(f"Step '{step.name}': the model call failed: {failure}")
    return grade_step(step, trial, api, session_id, user_id, out, settled)


def failure_in(api: EvalApi, session_id: str) -> str | None:
    """`model_failure` of the chat, or of any member's own chat when it is a group (ADR-110)."""
    session = api.session(session_id)
    transcripts = [session["messages"], *(api.transcript(m["session_id"]) for m in session.get("members", []))]
    # TS: next(...) over a generator is like Array.find over the mapped values: the first that failed, or None.
    return next((failure for messages in transcripts if (failure := model_failure(messages)) is not None), None)


def model_failure(messages: list[dict[str, Any]]) -> str | None:
    """The error of the chat's newest reply when the model call behind it failed; None when it answered."""
    for message in reversed(messages):
        if message.get("role") == "assistant":
            failed = message.get("stop_reason") == "error"
            return (message.get("error_message") or "unknown error") if failed else None
    return None


def settle(
    api: EvalApi, session_id: str, timeout: float, answer: Decision | None, trial: Trial, quiet: float = QUIET_SECONDS
) -> str:
    """Wait until the chat is quiet for `quiet` seconds or waits on an approval; with `answer`, answer each approval.

    Returns `quiet` or `waiting on <tool>`. Raises `TrialError` at `timeout`.
    """
    deadline = trial.clock() + timeout
    quiet_since: float | None = None
    answered: set[str] = set()
    while trial.clock() < deadline:
        session = api.session(session_id)
        if session["awaiting_approval"] and (waiting := api.waiting_approval(session_id)) is not None:
            quiet_since = None
            call_id = waiting["tool_call_id"]
            if answer is None:
                return f"waiting on {waiting['tool_name']}"
            if call_id not in answered:
                api.answer(session_id, call_id, answer)
                answered.add(call_id)
        elif not session["running"] and api.running_tasks(session_id) == 0:
            now = trial.clock()
            quiet_since = quiet_since if quiet_since is not None else now
            if now - quiet_since >= quiet:
                return "quiet"
        else:
            quiet_since = None
        trial.sleep(POLL_SECONDS)
    raise TrialError(f"The chat was still busy after {timeout:.0f}s (the step's timeout_sec).")


def grade_step(
    step: Step, trial: Trial, api: EvalApi, session_id: str, user_id: str, out: Path, settled: str
) -> StepResult:
    """Run the step's grader and read its `reward.json`; a grader that breaks makes the step errored, never failed."""
    (out / "reply.md").write_text(grade.last_reply(api.session(session_id)["messages"]) + "\n")
    reward_path = out / grade.REWARD_FILE
    reward_path.unlink(missing_ok=True)
    env = {
        **os.environ,
        grade.API_URL: trial.api_url,
        grade.TOKEN: trial.signin.token(user_id),
        grade.SESSION_ID: session_id,
        grade.OUT: str(out),
    }
    try:
        run = subprocess.run(
            [sys.executable, str(step.grader)],
            cwd=step.grader.parent,
            env=env,
            capture_output=True,
            text=True,
            timeout=GRADER_TIMEOUT_SECONDS,
        )
    except subprocess.TimeoutExpired as exc:
        raise TrialError(f"The grader of step '{step.name}' ran over {GRADER_TIMEOUT_SECONDS:.0f}s.") from exc
    (out / "grader.log").write_text(run.stdout + run.stderr)
    checks = read_reward(reward_path)
    if run.returncode != 0 or checks is None:
        last = (run.stderr or run.stdout).strip().splitlines()[-1:] or ["no output"]
        raise TrialError(f"The grader of step '{step.name}' broke (exit {run.returncode}): {last[0]}")
    reward = checks.pop("reward")
    failed = [name for name, value in checks.items() if not value]
    return StepResult(
        name=step.name,
        outcome="passed" if reward == 1 else "failed",
        settled=settled,
        checks=checks,
        error=f"step '{step.name}' failed: {', '.join(failed)}" if reward != 1 else None,
    )


def read_reward(path: Path) -> dict[str, int] | None:
    """`reward.json` as checks of 0 or 1 with a `reward` key; None when it is missing or malformed."""
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        return None
    valid = isinstance(data, dict) and "reward" in data and all(value in (0, 1) for value in data.values())
    return {str(key): int(value) for key, value in data.items()} if valid else None


def cost_of(api: EvalApi, session_id: str) -> float:
    """What the chat's model calls cost, in USD (ADR-019); 0 when it can't be read."""
    # shortcut: a subagent's calls are in its own chat and not counted; add them when a task uses subagents.
    try:
        messages = api.session(session_id)["messages"]
    except EvalApiError:
        return 0.0
    total = sum(m.get("usage", {}).get("cost", {}).get("total", 0) for m in messages if m.get("role") == "assistant")
    # A group's own transcript holds what each member's turn cost (ADR-110).
    total += sum(m["cost"]["total"] for m in messages if m.get("role") == "member_turn")
    return round(total, 6)


def write_json(path: Path, value: object) -> None:
    """Write `value` as indented JSON."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, indent=2) + "\n")


def oracle_agent() -> Agent:
    """The scripted model that proves graders."""
    return Agent(kind="oracle", model=ORACLE_MODEL)
