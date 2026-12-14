"""A playbook's shape and its plan (ADR-057 §1, §4): steps, inputs, embeds flattened, cycles and depth refused.

Pure: it takes the user's playbooks as values and returns the plan or raises `PlanError` with a message for the
user. The API calls it on save (`check_structure`, `unknown_placeholders`) and on start (`build_plan`).
"""

import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Annotated, Literal

from pydantic import BaseModel, Field

MAX_STEPS = 20
"""Steps one playbook holds, embeds counted as one."""
MAX_PLAN_STEPS = 40
"""Prompt steps once every embed is flattened."""
MAX_DEPTH = 3
"""Levels of playbooks: one, one it embeds, and one that embeds."""
MAX_INPUTS = 10
MAX_TITLE_CHARS = 80
MAX_PROMPT_CHARS = 4_000
MAX_VALUE_CHARS = 2_000
INPUT_NAME_PATTERN = r"^[a-z][a-z0-9_]{0,31}$"

# `{{name}}`, spaces inside the braces allowed; anything else in braces is left as text.
PLACEHOLDER = re.compile(r"\{\{\s*([a-z][a-z0-9_]{0,31})\s*\}\}")


class PlanError(Exception):
    """Why a playbook can't be saved or started, worded for the user."""


# TS: a Pydantic model is a zod schema and its type in one; `Literal` tags it for the union below.
class PromptStep(BaseModel):
    """A step that sends one prompt, optionally limited to some of the session's tools."""

    kind: Literal["prompt"] = "prompt"
    title: str = Field(min_length=1, max_length=MAX_TITLE_CHARS)
    prompt: str = Field(min_length=1, max_length=MAX_PROMPT_CHARS)
    tools: list[str] | None = None
    """The tools this step may use; None means every tool the session has."""


class EmbedStep(BaseModel):
    """A step that runs another of the user's playbooks here, by id so a rename never breaks it."""

    kind: Literal["playbook"] = "playbook"
    playbook_id: str


# TS: a discriminated union, narrowed by `kind` when parsing JSON, like `z.discriminatedUnion("kind", ...)`.
type Step = Annotated[PromptStep | EmbedStep, Field(discriminator="kind")]


class PlaybookInput(BaseModel):
    """A named value the prompts use as `{{name}}`; one with no default must be given at start."""

    name: str = Field(pattern=INPUT_NAME_PATTERN)
    description: str = Field(default="", max_length=200)
    default: str | None = Field(default=None, max_length=MAX_VALUE_CHARS)


class PlanStep(BaseModel):
    """One prompt step of a plan, its inputs filled in, and which playbook it came from."""

    title: str
    prompt: str
    tools: list[str] | None = None
    source: str
    """The name of the playbook that holds this step (an embedded one names itself)."""


@dataclass(frozen=True)
class PlaybookSpec:
    """What building a plan needs to know about one playbook."""

    id: str
    name: str
    inputs: Sequence[PlaybookInput]
    steps: Sequence[PromptStep | EmbedStep]


# Called for each prompt step a walk reaches, with the playbook that holds it.
# TS: type Visit = (step: PromptStep, source: PlaybookSpec) => void
type Visit = Callable[[PromptStep, PlaybookSpec], None]


def unknown_placeholders(steps: Sequence[PromptStep | EmbedStep], inputs: Sequence[PlaybookInput]) -> list[str]:
    """Placeholders in the prompts that name no declared input, in order, once each."""
    declared = {i.name for i in inputs}
    found: list[str] = []
    for step in steps:
        if isinstance(step, PromptStep):
            for name in PLACEHOLDER.findall(step.prompt):
                if name not in declared and name not in found:
                    found.append(name)
    return found


def check_structure(root: PlaybookSpec, playbooks: Mapping[str, PlaybookSpec]) -> None:
    """Refuse a playbook whose embeds are missing, loop, go too deep or flatten past the step cap."""
    count = _walk(root, playbooks, (), lambda step, source: None)
    if count > MAX_PLAN_STEPS:
        raise PlanError(f"With its embeds this playbook has {count} steps; at most {MAX_PLAN_STEPS} can run.")


def build_plan(root: PlaybookSpec, playbooks: Mapping[str, PlaybookSpec], values: Mapping[str, str]) -> list[PlanStep]:
    """The steps a run sends, in order: embeds flattened, `{{name}}` filled from `values` or defaults."""
    declared = {i.name for i in root.inputs}
    for name in values:
        if name not in declared:
            raise PlanError(f'"{root.name}" has no input called {name}.')
    plan: list[PlanStep] = []

    def add(step: PromptStep, source: PlaybookSpec) -> None:
        """Fill one step's placeholders for the playbook that holds it."""
        filled = _values_for(source, root, values)
        # One pass: a value holding `{{x}}` stays as typed.
        text = PLACEHOLDER.sub(lambda m: filled.get(m.group(1), m.group(0)), step.prompt)
        plan.append(PlanStep(title=step.title, prompt=text, tools=step.tools, source=source.name))

    count = _walk(root, playbooks, (), add)
    if count > MAX_PLAN_STEPS:
        raise PlanError(f"With its embeds this playbook has {count} steps; at most {MAX_PLAN_STEPS} can run.")
    return plan


def _values_for(source: PlaybookSpec, root: PlaybookSpec, values: Mapping[str, str]) -> dict[str, str]:
    """The input values `source` sees: the top playbook's by name, else its own defaults; a gap is refused."""
    out: dict[str, str] = {}
    for item in source.inputs:
        given = values.get(item.name)
        if given is None:
            # The top playbook's default counts for an embedded playbook too: it shares the name.
            top = next((i for i in root.inputs if i.name == item.name), None)
            given = top.default if top is not None and top.default is not None else item.default
        if given is None:
            if source.id == root.id:
                raise PlanError(f'"{root.name}" needs a value for {item.name}.')
            raise PlanError(
                f'"{source.name}", embedded in "{root.name}", needs a value for {item.name}. '
                f'Add an input called {item.name} to "{root.name}" or a default to "{source.name}".'
            )
        out[item.name] = given
    return out


def _walk(
    spec: PlaybookSpec,
    playbooks: Mapping[str, PlaybookSpec],
    path: tuple[PlaybookSpec, ...],
    visit: Visit,
) -> int:
    """Visit every prompt step under `spec` depth first; returns how many there were. Raises on a bad embed."""
    path = (*path, spec)
    if len(path) > MAX_DEPTH:
        names = " → ".join(p.name for p in path)
        raise PlanError(f"Playbooks can embed at most {MAX_DEPTH} levels deep: {names}.")
    count = 0
    for step in spec.steps:
        if isinstance(step, PromptStep):
            visit(step, spec)
            count += 1
            # Stop early on a huge plan instead of walking it all.
            if count > MAX_PLAN_STEPS:
                return count
            continue
        target = playbooks.get(step.playbook_id)
        if target is None:
            raise PlanError(f'"{spec.name}" embeds a playbook that no longer exists. Remove that step.')
        if any(p.id == target.id for p in path):
            names = " → ".join(p.name for p in (*path, target))
            raise PlanError(f"Playbooks can't embed each other in a loop: {names}.")
        count += _walk(target, playbooks, path, visit)
        if count > MAX_PLAN_STEPS:
            return count
    return count
