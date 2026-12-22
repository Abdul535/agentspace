"""HTTP routes for playbooks (ADR-057): save the caller's own, and start or resume one in a chat.

`/playbooks` saves, changes and deletes the caller's playbooks (ADR-025: another user's is a 404, also as an embed).
`/sessions/{id}/playbook` starts one and streams its run like a prompt; `.../playbook/resume` picks up where the
transcript stopped. Whether and where a playbook stands is read from the transcript (`playbooks/follow.py`).
"""

from collections.abc import AsyncIterable, Sequence
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Response, status
from fastapi.sse import EventSourceResponse, ServerSentEvent
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import func, update
from sqlalchemy.exc import IntegrityError
from sqlmodel import col, select
from sqlmodel.ext.asyncio.session import AsyncSession

from agentspace.agent.compaction import build_context
from agentspace.agent.loop import can_continue
from agentspace.agent.messages import AgentMessage, PlaybookStepMessage
from agentspace.agent.prompt_templates import TEMPLATE_NAME_PATTERN
from agentspace.api.deps import DBDep, RunnableSessionDep, RunsDep, SessionRowDep, StoreDep, UserDep, queue_run, spends
from agentspace.api.sessions import RUN_EVENTS, no_transform, stream
from agentspace.playbooks.follow import Follower, first_step
from agentspace.playbooks.models import PlaybookRow
from agentspace.playbooks.plan import (
    MAX_INPUTS,
    MAX_STEPS,
    MAX_VALUE_CHARS,
    PlanError,
    PlaybookInput,
    PlaybookSpec,
    Step,
    build_plan,
    check_structure,
    unknown_placeholders,
)
from agentspace.runs import QueuedRun
from agentspace.session.db import release
from agentspace.session.models import UserRow, utcnow

router = APIRouter(prefix="/playbooks", tags=["playbooks"])
runs_router = APIRouter(prefix="/sessions", tags=["playbooks"])

MAX_PLAYBOOKS = 50
"""Per user; checked under a lock on the user's row, so two creates at once can't both pass."""
MAX_NAME_CHARS = 40
MAX_DESCRIPTION_CHARS = 200


def _unique_inputs(inputs: list[PlaybookInput]) -> list[PlaybookInput]:
    """Refuse two inputs with one name: a placeholder must mean one thing."""
    names = [i.name for i in inputs]
    if len(set(names)) != len(names):
        raise ValueError("Two inputs have the same name.")
    return inputs


# TS: a Pydantic model is a zod schema and its type in one; FastAPI validates the body with it (422 on failure).
class PlaybookCreate(BaseModel):
    """A new playbook."""

    name: str = Field(pattern=TEMPLATE_NAME_PATTERN, max_length=MAX_NAME_CHARS)
    description: str = Field(default="", max_length=MAX_DESCRIPTION_CHARS)
    inputs: list[PlaybookInput] = Field(default_factory=list, max_length=MAX_INPUTS)
    steps: list[Step] = Field(min_length=1, max_length=MAX_STEPS)

    # TS: like zod's `.refine()` on one field; raising ValueError gives a 422 with the message.
    @field_validator("inputs")
    @classmethod
    def _inputs(cls, inputs: list[PlaybookInput]) -> list[PlaybookInput]:
        """Input names are unique."""
        return _unique_inputs(inputs)


class PlaybookUpdate(BaseModel):
    """Fields to change, and the version they were edited from; unset fields stay."""

    version: int
    """The version the client loaded; a save from an older one is a 409."""
    name: str | None = Field(default=None, pattern=TEMPLATE_NAME_PATTERN, max_length=MAX_NAME_CHARS)
    description: str | None = Field(default=None, max_length=MAX_DESCRIPTION_CHARS)
    inputs: list[PlaybookInput] | None = Field(default=None, max_length=MAX_INPUTS)
    steps: list[Step] | None = Field(default=None, min_length=1, max_length=MAX_STEPS)

    @field_validator("inputs")
    @classmethod
    def _inputs(cls, inputs: list[PlaybookInput] | None) -> list[PlaybookInput] | None:
        """Input names are unique."""
        return None if inputs is None else _unique_inputs(inputs)


class PlaybookPublic(BaseModel):
    """A playbook as the API returns it."""

    id: str
    name: str
    description: str
    inputs: list[PlaybookInput]
    steps: list[Step]
    version: int
    created_at: str
    updated_at: str


class PlaybookStart(BaseModel):
    """Which playbook to start in this chat, and its input values."""

    playbook_id: str
    inputs: dict[str, Annotated[str, Field(max_length=MAX_VALUE_CHARS)]] = Field(
        default_factory=dict, max_length=MAX_INPUTS
    )


class _Stored(BaseModel):
    """A row's JSON columns, typed."""

    inputs: list[PlaybookInput]
    steps: list[Step]


def spec_of(row: PlaybookRow) -> PlaybookSpec:
    """What the plan builder needs from a row."""
    stored = _Stored(inputs=row.inputs, steps=row.steps)
    return PlaybookSpec(id=row.id, name=row.name, inputs=stored.inputs, steps=stored.steps)


def public(row: PlaybookRow) -> PlaybookPublic:
    """The API's view of a playbook row."""
    spec = spec_of(row)
    return PlaybookPublic(
        id=row.id,
        name=row.name,
        description=row.description,
        inputs=list(spec.inputs),
        steps=list(spec.steps),
        version=row.version,
        created_at=row.created_at.isoformat(),
        updated_at=row.updated_at.isoformat(),
    )


async def users_playbooks(db: AsyncSession, user_id: str) -> list[PlaybookRow]:
    """Every playbook of the user, sorted by name: at most `MAX_PLAYBOOKS`, so one query is enough."""
    rows = await db.exec(select(PlaybookRow).where(PlaybookRow.user_id == user_id).order_by(col(PlaybookRow.name)))
    return list(rows.all())


async def owned(db: AsyncSession, user_id: str, playbook_id: str) -> PlaybookRow:
    """The caller's playbook with this id, or the same 404 whether it's missing or someone else's."""
    row = await db.get(PlaybookRow, playbook_id)
    if row is None or row.user_id != user_id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "No such playbook.")
    return row


def unprocessable(text: str) -> HTTPException:
    """A 422 with a message for the user."""
    return HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, text)


def check(candidate: PlaybookSpec, others: Sequence[PlaybookRow]) -> None:
    """Refuse a playbook whose placeholders name no input, or whose embeds are missing, loop or go too deep."""
    if names := unknown_placeholders(candidate.steps, candidate.inputs):
        listed = ", ".join("{{" + n + "}}" for n in names)
        raise unprocessable(f"{listed} names no input. Add the input or fix the spelling.")
    every = {row.id: spec_of(row) for row in others if row.id != candidate.id}
    every[candidate.id] = candidate
    try:
        check_structure(candidate, every)
    except PlanError as exc:
        raise unprocessable(str(exc)) from exc


async def commit_or_conflict(db: AsyncSession, name: str) -> None:
    """Commit, turning the unique `(user_id, name)` constraint into a 409 that names the clash."""
    try:
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise HTTPException(status.HTTP_409_CONFLICT, f"You already have a playbook called {name}.") from exc


def dumped(inputs: Sequence[PlaybookInput], steps: Sequence[BaseModel]) -> tuple[list[dict], list[dict]]:
    """Inputs and steps as the JSON the row stores."""
    return [i.model_dump() for i in inputs], [s.model_dump() for s in steps]


@router.get("")
async def list_playbooks(db: DBDep, user: UserDep) -> list[PlaybookPublic]:
    """The caller's playbooks, sorted by name."""
    return [public(row) for row in await users_playbooks(db, user.id)]


@router.get("/{playbook_id}")
async def get_playbook(playbook_id: str, db: DBDep, user: UserDep) -> PlaybookPublic:
    """One of the caller's playbooks."""
    return public(await owned(db, user.id, playbook_id))


@router.post("", status_code=status.HTTP_201_CREATED)
async def create_playbook(body: PlaybookCreate, db: DBDep, user: UserDep) -> PlaybookPublic:
    """Save a new playbook; 409 when the name is taken or the user is at the limit, 422 when it can't run."""
    # Lock the user's row first, so a second create waits here and then counts this one (no check-then-act race).
    await db.exec(select(UserRow).where(UserRow.id == user.id).with_for_update())
    count = (await db.exec(select(func.count()).select_from(PlaybookRow).where(PlaybookRow.user_id == user.id))).one()
    if count >= MAX_PLAYBOOKS:
        await db.rollback()
        raise HTTPException(
            status.HTTP_409_CONFLICT, f"You can save at most {MAX_PLAYBOOKS} playbooks. Delete one to add another."
        )
    row = PlaybookRow(user_id=user.id, name=body.name, description=body.description.strip())
    check(
        PlaybookSpec(id=row.id, name=row.name, inputs=body.inputs, steps=body.steps), await users_playbooks(db, user.id)
    )
    row.inputs, row.steps = dumped(body.inputs, body.steps)
    db.add(row)
    await commit_or_conflict(db, body.name)
    await db.refresh(row)
    return public(row)


@router.patch("/{playbook_id}")
async def update_playbook(playbook_id: str, change: PlaybookUpdate, db: DBDep, user: UserDep) -> PlaybookPublic:
    """Save a new version; 409 when another tab saved first or the new name is taken, 422 when it can't run."""
    row = await owned(db, user.id, playbook_id)
    current = spec_of(row)
    name = change.name if change.name is not None else row.name
    inputs = change.inputs if change.inputs is not None else list(current.inputs)
    steps = change.steps if change.steps is not None else list(current.steps)
    check(PlaybookSpec(id=row.id, name=name, inputs=inputs, steps=steps), await users_playbooks(db, user.id))
    stored_inputs, stored_steps = dumped(inputs, steps)
    # Conditional on the version the client edited: zero rows means another save got there first.
    result = await db.exec(
        update(PlaybookRow)
        .where(col(PlaybookRow.id) == row.id, col(PlaybookRow.version) == change.version)
        .values(
            name=name,
            description=(change.description if change.description is not None else row.description).strip(),
            inputs=stored_inputs,
            steps=stored_steps,
            version=PlaybookRow.version + 1,
            updated_at=utcnow(),
        )
    )
    if result.rowcount == 0:
        await db.rollback()
        raise HTTPException(
            status.HTTP_409_CONFLICT, "This playbook was changed somewhere else. Reload it, then make your edit again."
        )
    await commit_or_conflict(db, name)
    await db.refresh(row)
    return public(row)


@router.delete("/{playbook_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_playbook(playbook_id: str, db: DBDep, user: UserDep) -> Response:
    """Delete a playbook; 409 while another of the user's playbooks embeds it."""
    row = await owned(db, user.id, playbook_id)
    users = [r for r in await users_playbooks(db, user.id) if r.id != row.id]
    embedders = [r.name for r in users if any(s.get("playbook_id") == row.id for s in r.steps)]
    if embedders:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            f"{', '.join(embedders)} embed{'s' if len(embedders) == 1 else ''} this playbook. "
            "Remove it from there first.",
        )
    # shortcut: an embed saved in the moment between this check and the delete dangles; starting that playbook
    # then says the embed no longer exists. A row lock on every embedder would close it, if it ever matters.
    await db.delete(row)
    await db.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


async def queue_start(
    body: PlaybookStart, session: RunnableSessionDep, store: StoreDep, runs: RunsDep, user: UserDep
) -> QueuedRun:
    """Build the plan and queue a playbook run with its first step; the session takes the playbook's name as title."""
    row = await owned(store.db, user.id, body.playbook_id)
    every = {r.id: spec_of(r) for r in await users_playbooks(store.db, user.id)}
    try:
        plan = build_plan(spec_of(row), every, body.inputs)
    except PlanError as exc:
        raise unprocessable(str(exc)) from exc
    queued = await queue_run(runs, session, store, "playbook", prompt=first_step(row.id, row.name, row.version, plan))
    if session.title is None:
        await store.set_title(session, row.name)
    return queued


async def queue_resume(session: RunnableSessionDep, store: StoreDep, runs: RunsDep) -> QueuedRun:
    """Queue a playbook run from where the transcript stopped; 422 when there is nothing to resume."""
    # What a playbook run would read (ADR-077): from the latest step on, and the first step with the plan.
    history = await store.history(session.id, playbook=True)
    messages = [*history.earlier, *history.messages]
    follower = Follower.resume(messages, max_turns=1)
    if follower is None:
        has_step = any(isinstance(m, PlaybookStepMessage) for m in messages)
        raise unprocessable(
            "The conversation moved on after the playbook stopped, so it can't be resumed. Start it again."
            if has_step
            else "There is no playbook in this chat to resume."
        )
    if follower.finished:
        raise unprocessable("The playbook already finished. Start it again to run it once more.")
    if can_continue(build_context(history.messages)):
        # The stopped or failed step is asked again.
        return await queue_run(runs, session, store, "playbook", refuse=_still_resumable)
    # The step had answered when the run stopped: send the next one.
    return await queue_run(runs, session, store, "playbook", prompt=follower.next_step(), refuse=_still_resumable)


def _still_resumable(messages: list[AgentMessage]) -> str | None:
    """Checked again under the session's run slot, in case a message landed since the first look."""
    if Follower.resume(messages, max_turns=1) is None:
        return "The conversation moved on after the playbook stopped, so it can't be resumed. Start it again."
    return None


@runs_router.post(
    "/{session_id}/playbook",
    response_class=EventSourceResponse,
    responses=RUN_EVENTS,
    dependencies=[Depends(no_transform)],
)
@spends("runs")
async def start_playbook(
    queued: Annotated[QueuedRun, Depends(queue_start)], session: SessionRowDep, store: StoreDep, runs: RunsDep
) -> AsyncIterable[ServerSentEvent]:
    """Start one of the caller's playbooks in this chat and stream its run like `POST .../messages`.

    404 for a playbook that isn't the caller's, 422 for missing or unknown inputs or a broken embed, 409 busy.
    """
    await release(store.db)
    async for event in stream(runs, session.id, queued.run_id, queued.start_id):
        yield event


@runs_router.post(
    "/{session_id}/playbook/resume",
    response_class=EventSourceResponse,
    responses=RUN_EVENTS,
    dependencies=[Depends(no_transform)],
)
@spends("runs")
async def resume_playbook(
    queued: Annotated[QueuedRun, Depends(queue_resume)], session: SessionRowDep, store: StoreDep, runs: RunsDep
) -> AsyncIterable[ServerSentEvent]:
    """Resume the chat's stopped playbook: its failed or stopped step again, or the next one; streams the run.

    422 when the playbook finished or the user wrote after its last step.
    """
    await release(store.db)
    async for event in stream(runs, session.id, queued.run_id, queued.start_id):
        yield event
