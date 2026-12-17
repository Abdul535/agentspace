"""Reads an eval task folder (ADR-066 §1) into a checked `Task`, or says exactly what is wrong with it."""

import re
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from agentspace.agent.skills import load_skills, read_skill_body

SLUG = r"^[a-z0-9][a-z0-9-]*$"
"""What a task or step name may look like: it becomes a folder name in the run's output."""
SINGLE_STEP = "main"
"""The name of the one step of a task with no `[[steps]]`."""


class TaskError(Exception):
    """A task folder that can't be run, with the path and what to fix."""


# TS: like a zod schema with `.strict()`: a misspelt key is an error, not silently ignored.
class _Strict(BaseModel):
    """A `task.toml` table: unknown keys are refused, so a typo can't quietly change a task."""

    model_config = ConfigDict(extra="forbid")


class _Metadata(_Strict):
    capability: str = Field(min_length=1, max_length=60)
    """Groups the task's score in the report, e.g. "memory"."""


class _Agent(_Strict):
    timeout_sec: float = Field(default=300, gt=0, le=3600)
    """How long one step may take, from its message (or approval answer) until the chat settles."""


class _Session(_Strict):
    approval_mode: Literal["ask", "full"] = "full"
    """`ask` for tasks that test asking first; `full` (every tool runs without asking) otherwise."""


class _Step(_Strict):
    name: str = Field(pattern=SLUG, max_length=60)
    action: Literal["allow", "deny", "yes"] | None = None
    """`allow`/`deny`: answer the tool calls the chat waits on instead of sending a message. `yes`: the user says
    yes, by clicking Allow on a waiting call or, when none waits, by sending `instruction.md`. None: send it."""
    new_chat: bool = False
    """Start a new chat (same user) for this step and every later one, e.g. to check what a later chat remembers."""


class _TaskToml(_Strict):
    # TS: Field(default_factory=X) is like `= new X()` per instance, so two tasks never share one default object.
    metadata: _Metadata
    agent: _Agent = Field(default_factory=_Agent)
    session: _Session = Field(default_factory=_Session)
    steps: list[_Step] = []


# TS: a frozen dataclass is a readonly record: `{ readonly name: string; ... }` with a constructor.
@dataclass(frozen=True)
class Step:
    """One step of a task: the user's next message or approval answer, and the grader that checks what followed."""

    name: str
    folder: Path
    message: str | None
    """The user's message; None for an approval step."""
    action: Literal["allow", "deny", "yes"] | None
    """The approval answer; None for a message step. A `yes` step has both; the others exactly one of them."""
    new_chat: bool
    """The step starts a new chat for the same user."""
    grader: Path
    oracle: Path | None
    """`solution/oracle.json`: the scripted model's replies for the `oracle` agent; None when the task has none."""


@dataclass(frozen=True)
class SetupSkill:
    """A skill the trial user has before the chat starts, as the API's `POST /skills` takes it."""

    name: str
    description: str
    body: str


@dataclass(frozen=True)
class Task:
    """A checked task folder, ready to run."""

    name: str
    folder: Path
    capability: str
    timeout_sec: float
    approval_mode: Literal["ask", "full"]
    steps: tuple[Step, ...]
    skills: tuple[SetupSkill, ...] = ()
    """`setup/skills/<name>/SKILL.md`: saved as the trial user's own skills before the first step (ADR-069 §5)."""
    workspace: tuple[tuple[str, bytes], ...] = ()
    """`setup/workspace/**`: (path in the workspace, bytes) put in the first chat's workspace before the first step."""


def load_task(folder: Path) -> Task:
    """The task in `folder`; raises `TaskError` naming the file and the problem when it can't be run."""
    folder = folder.resolve()
    if not folder.name or not _matches_slug(folder.name):
        raise TaskError(f"{folder}: a task folder's name is lowercase letters, digits and dashes.")
    config = _read_toml(folder / "task.toml")
    # A task with no `[[steps]]` is one step whose files sit at the top of the folder.
    entries = config.steps or [_Step(name=SINGLE_STEP)]
    if len({step.name for step in entries}) != len(entries):
        raise TaskError(f"{folder / 'task.toml'}: two steps have the same name.")
    steps = tuple(_load_step(folder if not config.steps else folder / "steps" / entry.name, entry) for entry in entries)
    return Task(
        name=folder.name,
        folder=folder,
        capability=config.metadata.capability,
        timeout_sec=config.agent.timeout_sec,
        approval_mode=config.session.approval_mode,
        steps=steps,
        skills=_load_setup_skills(folder / "setup" / "skills"),
        workspace=_load_setup_workspace(folder / "setup" / "workspace"),
    )


def find_tasks(root: Path) -> list[Path]:
    """Every task folder under `root` (a folder holding `task.toml`), by name; `root` itself if it is one."""
    if (root / "task.toml").is_file():
        return [root]
    # TS: sorted(...) is like [...].sort() on a copy; this is a filter over the children.
    return sorted(child for child in root.iterdir() if (child / "task.toml").is_file())


def _matches_slug(name: str) -> bool:
    """Whether `name` is a valid task or step name."""
    return re.fullmatch(SLUG, name) is not None


def _read_toml(path: Path) -> _TaskToml:
    """`task.toml`, parsed and checked."""
    try:
        # TS: `with` closes the file when the block ends, like try/finally around open/close.
        with path.open("rb") as file:
            raw = tomllib.load(file)
    except FileNotFoundError as exc:
        raise TaskError(f"{path}: missing.") from exc
    except tomllib.TOMLDecodeError as exc:
        raise TaskError(f"{path}: not valid TOML: {exc}") from exc
    try:
        return _TaskToml.model_validate(raw)
    except ValidationError as exc:
        problems = "; ".join(f"{'.'.join(map(str, e['loc']))}: {e['msg']}" for e in exc.errors())
        raise TaskError(f"{path}: {problems}") from exc


def _load_setup_skills(folder: Path) -> tuple[SetupSkill, ...]:
    """The skills in `folder`, read as the app reads a skills folder; a skill it would skip is a `TaskError`."""
    if not folder.is_dir():
        return ()
    skills, diagnostics = load_skills(folder)
    if diagnostics:
        raise TaskError(f"{folder}: {'; '.join(diagnostics)}")
    return tuple(SetupSkill(skill.name, skill.description, read_skill_body(skill)) for skill in skills)


def _load_setup_workspace(folder: Path) -> tuple[tuple[str, bytes], ...]:
    """Every file under `folder` as (its path relative to `folder`, its bytes), sorted; none when it is missing."""
    if not folder.is_dir():
        return ()
    # TS: rglob("*") walks the whole tree, like a recursive readdir; the comprehension keeps the files.
    return tuple(
        (path.relative_to(folder).as_posix(), path.read_bytes()) for path in sorted(folder.rglob("*")) if path.is_file()
    )


def _load_step(folder: Path, entry: _Step) -> Step:
    """One step's files, checked: a message or an action (never both), and a grader."""
    instruction = folder / "instruction.md"
    message = instruction.read_text(encoding="utf-8").strip() if instruction.is_file() else None
    if entry.action in (None, "yes") and not message:
        raise TaskError(f"{instruction}: missing or empty; step '{entry.name}' sends this as the user's message.")
    if entry.action in ("allow", "deny") and message is not None:
        raise TaskError(f"{instruction}: step '{entry.name}' answers approvals (`action`), so it sends no message.")
    grader = folder / "tests" / "test.py"
    if not grader.is_file():
        raise TaskError(f"{grader}: missing; every step has a grader.")
    oracle = folder / "solution" / "oracle.json"
    return Step(
        name=entry.name,
        folder=folder,
        message=message,
        action=entry.action,
        new_chat=entry.new_chat,
        grader=grader,
        oracle=oracle if oracle.is_file() else None,
    )
