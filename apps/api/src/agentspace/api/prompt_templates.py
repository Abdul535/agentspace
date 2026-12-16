"""HTTP routes for prompt templates and slash commands (ADR-044).

`/prompt-templates` saves, changes and deletes the caller's own templates (ADR-025: another user's is a 404).
`/commands` lists what the composer's `/` menu offers (templates, then skills) and expands typed text into the
prompt to send. Expansion happens here, before sending, so the send path itself never changes.
"""

from typing import Literal

from asyncer import asyncify
from fastapi import APIRouter, HTTPException, Response, status
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import func
from sqlalchemy.exc import IntegrityError
from sqlmodel import col, select
from sqlmodel.ext.asyncio.session import AsyncSession

from agentspace.agent.prompt_templates import (
    MAX_NAME_LENGTH,
    SKILL_PREFIX,
    TEMPLATE_NAME_PATTERN,
    ExpansionTooLongError,
    MissingArgumentsError,
    argument_hint,
    expand_skill,
    expand_template,
    parse_command,
)
from agentspace.agent.skills import Skill, read_skill_body
from agentspace.api.deps import DBDep, SettingsDep, UserDep
from agentspace.config import Settings
from agentspace.session.models import PromptTemplateRow, UserRow, utcnow
from agentspace.skills.shelf import load_shelf

templates_router = APIRouter(prefix="/prompt-templates", tags=["prompt-templates"])
commands_router = APIRouter(prefix="/commands", tags=["prompt-templates"])

MAX_TEMPLATES = 100
"""Per user; checked under a lock on the user's row, so two creates at once can't both pass."""
MAX_BODY_CHARS = 10_000
MAX_DESCRIPTION_CHARS = 200
MAX_EXPANDED_CHARS = 100_000
"""The prompt a command turns into, a skill's instructions included."""
# What the menu shows of a body when the template has no description, as pi does.
FALLBACK_DESCRIPTION_CHARS = 60


def _not_blank(value: str) -> str:
    """Refuse a body of only spaces: it would expand into an empty prompt."""
    if not value.strip():
        raise ValueError("Write the prompt the command sends.")
    return value


# TS: a Pydantic model is a zod schema and its type in one; FastAPI validates the body with it (422 on failure).
class PromptTemplateCreate(BaseModel):
    """A new template."""

    name: str = Field(pattern=TEMPLATE_NAME_PATTERN, max_length=MAX_NAME_LENGTH)
    description: str = Field(default="", max_length=MAX_DESCRIPTION_CHARS)
    body: str = Field(min_length=1, max_length=MAX_BODY_CHARS)

    # TS: like zod's `.refine()` on one field; raising ValueError gives a 422 with the message.
    @field_validator("body")
    @classmethod
    def _body_not_blank(cls, body: str) -> str:
        """A body must say something."""
        return _not_blank(body)

    @field_validator("description")
    @classmethod
    def _trim_description(cls, description: str) -> str:
        """Surrounding spaces from a paste are dropped."""
        return description.strip()


class PromptTemplateUpdate(BaseModel):
    """Fields to change; unset ones stay."""

    name: str | None = Field(default=None, pattern=TEMPLATE_NAME_PATTERN, max_length=MAX_NAME_LENGTH)
    description: str | None = Field(default=None, max_length=MAX_DESCRIPTION_CHARS)
    body: str | None = Field(default=None, min_length=1, max_length=MAX_BODY_CHARS)

    @field_validator("body")
    @classmethod
    def _body_not_blank(cls, body: str | None) -> str | None:
        """A body must say something."""
        return None if body is None else _not_blank(body)

    @field_validator("description")
    @classmethod
    def _trim_description(cls, description: str | None) -> str | None:
        """Surrounding spaces from a paste are dropped."""
        return None if description is None else description.strip()


class PromptTemplatePublic(BaseModel):
    """A template as the API returns it."""

    id: str
    name: str
    description: str
    body: str
    argument_hint: str
    """How to call it, worked out from its placeholders: `<1>` must be typed, `[2]` has a default."""
    created_at: str
    updated_at: str


class CommandInfo(BaseModel):
    """One entry of the composer's `/` menu."""

    name: str
    """What follows the `/`: a template's name, or `skill:<name>`."""
    description: str
    kind: Literal["template", "skill"]
    argument_hint: str


class ExpandRequest(BaseModel):
    """Text from the composer that starts with a command."""

    text: str = Field(max_length=MAX_EXPANDED_CHARS)


class Expanded(BaseModel):
    """The prompt to send in place of the typed command."""

    text: str
    command: str
    """The command it came from, without the slash."""


def public(row: PromptTemplateRow) -> PromptTemplatePublic:
    """The API's view of a template row."""
    return PromptTemplatePublic(
        id=row.id,
        name=row.name,
        description=row.description,
        body=row.body,
        argument_hint=argument_hint(row.body),
        created_at=row.created_at.isoformat(),
        updated_at=row.updated_at.isoformat(),
    )


def menu_description(row: PromptTemplateRow) -> str:
    """The template's description, or its body's first line cut short when it has none."""
    if row.description:
        return row.description
    first = next((line.strip() for line in row.body.splitlines() if line.strip()), "")
    return first if len(first) <= FALLBACK_DESCRIPTION_CHARS else first[:FALLBACK_DESCRIPTION_CHARS] + "…"


async def owned_template(db: AsyncSession, user_id: str, template_id: str) -> PromptTemplateRow:
    """The caller's template with this id, or the same 404 whether it's missing or someone else's."""
    row = await db.get(PromptTemplateRow, template_id)
    if row is None or row.user_id != user_id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "No such template.")
    return row


async def commit_or_conflict(db: AsyncSession, name: str) -> None:
    """Commit, turning the unique `(user_id, name)` constraint into a 409 that names the clash."""
    try:
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise HTTPException(status.HTTP_409_CONFLICT, f"You already have a template called /{name}.") from exc


@templates_router.get("")
async def list_templates(db: DBDep, user: UserDep) -> list[PromptTemplatePublic]:
    """The caller's templates, sorted by name."""
    rows = await db.exec(
        select(PromptTemplateRow).where(PromptTemplateRow.user_id == user.id).order_by(col(PromptTemplateRow.name))
    )
    return [public(row) for row in rows.all()]


@templates_router.post("", status_code=status.HTTP_201_CREATED)
async def create_template(body: PromptTemplateCreate, db: DBDep, user: UserDep) -> PromptTemplatePublic:
    """Save a new template; 409 when the name is taken or the user is at the limit."""
    # Lock the user's row first, so a second create waits here and then counts this one (no check-then-act race).
    await db.exec(select(UserRow).where(UserRow.id == user.id).with_for_update())
    count = (
        await db.exec(select(func.count()).select_from(PromptTemplateRow).where(PromptTemplateRow.user_id == user.id))
    ).one()
    if count >= MAX_TEMPLATES:
        await db.rollback()
        raise HTTPException(
            status.HTTP_409_CONFLICT, f"You can save at most {MAX_TEMPLATES} templates. Delete one to add another."
        )
    row = PromptTemplateRow(user_id=user.id, name=body.name, description=body.description, body=body.body)
    db.add(row)
    await commit_or_conflict(db, body.name)
    await db.refresh(row)
    return public(row)


@templates_router.patch("/{template_id}")
async def update_template(
    template_id: str, change: PromptTemplateUpdate, db: DBDep, user: UserDep
) -> PromptTemplatePublic:
    """Change a template; last write wins (one owner, ADR-044 §2). 409 when renamed onto another's name."""
    row = await owned_template(db, user.id, template_id)
    # TS: `exclude_unset` keeps only the fields the client sent, like a PATCH that skips undefined keys.
    for field, value in change.model_dump(exclude_unset=True, exclude_none=True).items():
        setattr(row, field, value)
    row.updated_at = utcnow()
    db.add(row)
    await commit_or_conflict(db, row.name)
    await db.refresh(row)
    return public(row)


@templates_router.delete("/{template_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_template(template_id: str, db: DBDep, user: UserDep) -> Response:
    """Delete a template; its command stops working at once."""
    row = await owned_template(db, user.id, template_id)
    await db.delete(row)
    await db.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


async def shelf_skills(db: AsyncSession, settings: Settings, user_id: str) -> list[Skill]:
    """The caller's skills, built-in and their own (ADR-016, ADR-069), reloaded as runs do; sorted by name."""
    return (await load_shelf(db, settings, user_id)).skills


@commands_router.get("")
async def list_commands(db: DBDep, user: UserDep, settings: SettingsDep) -> list[CommandInfo]:
    """The composer's `/` menu: the caller's templates by name, then every skill as `skill:<name>`."""
    rows = await db.exec(
        select(PromptTemplateRow).where(PromptTemplateRow.user_id == user.id).order_by(col(PromptTemplateRow.name))
    )
    templates = [
        CommandInfo(
            name=row.name, description=menu_description(row), kind="template", argument_hint=argument_hint(row.body)
        )
        for row in rows.all()
    ]
    skills = [
        CommandInfo(name=SKILL_PREFIX + skill.name, description=skill.description, kind="skill", argument_hint="")
        for skill in await shelf_skills(db, settings, user.id)
    ]
    return templates + skills


def unknown(name: str) -> HTTPException:
    """The 404 for a command the user doesn't have, saying how to send the text anyway."""
    return HTTPException(
        status.HTTP_404_NOT_FOUND,
        f"No command /{name}. Type / to see yours, or start the message with a space to send it as text.",
    )


@commands_router.post("/expand")
async def expand_command(body: ExpandRequest, db: DBDep, user: UserDep, settings: SettingsDep) -> Expanded:
    """The prompt a typed `/name args` stands for. 404 for an unknown command; 422 for missing arguments,
    an expansion that's too long, or text that isn't a command."""
    parsed = parse_command(body.text)
    if parsed is None:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "This text doesn't start with a /command.")
    name, args = parsed
    if name.startswith(SKILL_PREFIX):
        skill = next((s for s in await shelf_skills(db, settings, user.id) if SKILL_PREFIX + s.name == name), None)
        if skill is None:
            raise unknown(name)
        try:
            instructions = await asyncify(read_skill_body)(skill)
        except (OSError, UnicodeDecodeError) as exc:
            # Removed or broken between the scan and the read.
            raise HTTPException(status.HTTP_404_NOT_FOUND, f"Can't read the skill {name}: {exc}") from exc
        text = expand_skill(skill, instructions, args)
    else:
        row = (
            await db.exec(
                select(PromptTemplateRow).where(PromptTemplateRow.user_id == user.id, PromptTemplateRow.name == name)
            )
        ).first()
        if row is None:
            raise unknown(name)
        try:
            text = expand_template(row.body, args, MAX_EXPANDED_CHARS)
        except ExpansionTooLongError as exc:
            raise HTTPException(
                status.HTTP_422_UNPROCESSABLE_CONTENT,
                f"/{name} expands to more than {MAX_EXPANDED_CHARS:,} characters, too long to send.",
            ) from exc
        except MissingArgumentsError as exc:
            raise HTTPException(
                status.HTTP_422_UNPROCESSABLE_CONTENT,
                f"/{name} needs {exc.needed} argument{'s' if exc.needed != 1 else ''}, got {exc.given}. "
                f"Usage: /{name} {exc.usage}",
            ) from exc
    if len(text) > MAX_EXPANDED_CHARS:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            f"/{name} expands to {len(text):,} characters, too long to send (at most {MAX_EXPANDED_CHARS:,}).",
        )
    return Expanded(text=text, command=name)
