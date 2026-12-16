"""HTTP routes for the caller's skill shelf: the built-in skills (ADR-016) and their own (ADR-069).

Reads list the shelf, one skill, or a file inside one; each reloads the shelf, as runs do, so the web app is never
staler than its last fetch. Writes make, change and delete the caller's own skills; a built-in one is read-only.
"""

from datetime import datetime

from asyncer import asyncify
from fastapi import APIRouter, HTTPException, Response, status
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import func
from sqlalchemy.exc import IntegrityError
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from agentspace.agent.skills import (
    MAX_DESCRIPTION_LENGTH,
    MAX_NAME_LENGTH,
    NAME_PATTERN,
    Skill,
    SkillSource,
    format_skill_entry,
    format_skills_for_prompt,
    list_skill_files,
    load_skills,
    read_skill_body,
    read_skill_file,
)
from agentspace.api.deps import DBDep, SettingsDep, UserDep
from agentspace.config import Settings
from agentspace.session.models import UserRow, utcnow
from agentspace.skills.models import SkillRow
from agentspace.skills.shelf import load_shelf

router = APIRouter(prefix="/skills", tags=["skills"])

# Rough characters per token, as compaction estimates (ADR-009); good enough for "about how big".
CHARS_PER_TOKEN = 4

MAX_USER_SKILLS = 100
"""Per user; counted under a lock on the user's row, so two saves at once can't both pass (ADR-069 §1)."""
MAX_BODY_CHARS = 50_000
"""Under the 60,000 an `@` mention loads (ADR-064), with room for the block around it."""


# TS: a Pydantic model is a zod schema and its type in one; FastAPI validates and documents responses with it.
class SkillPublic(BaseModel):
    """What the model sees of a skill in its system prompt, plus its size."""

    name: str
    description: str
    location: str
    """The absolute path of its `SKILL.md`."""
    tokens: int
    """About how many tokens reading its `SKILL.md` adds to the model's context."""
    source: SkillSource
    """`built-in` ships with the app and is read-only; `user` is the caller's own, which they can edit."""


class SkillList(BaseModel):
    """Every skill a run would list, plus problems with the ones it skipped or would warn about."""

    skills_dir: str
    """Where the skills live; shown when there are none, so the user knows where to put one."""
    skills: list[SkillPublic]
    diagnostics: list[str]
    listing_tokens: int
    """About how many tokens the `<skills>` section costs on every model call."""


class SkillDetail(SkillPublic):
    """One skill with its instructions and what else its folder holds."""

    content: str
    """`SKILL.md` without its frontmatter, as Markdown."""
    prompt_entry: str
    """Its `<skill>` element, exactly as the system prompt lists it."""
    files: list[str]
    """Files in its folder, relative to it, `SKILL.md` first."""


class SkillFile(BaseModel):
    """A text file inside a skill's folder."""

    path: str
    content: str


def public(skill: Skill) -> SkillPublic:
    """The listing fields of a skill."""
    return SkillPublic(
        name=skill.name,
        description=skill.description,
        location=str(skill.file_path),
        tokens=skill.size // CHARS_PER_TOKEN,
        source=skill.source,
    )


async def find_skill(db: AsyncSession, settings: Settings, user_id: str, name: str) -> Skill:
    """The caller's skill with this name, or 404. Looked up by name only, so a request can't name an arbitrary path."""
    skill = (await load_shelf(db, settings, user_id)).find(name)
    if skill is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"No skill named '{name}'.")
    return skill


@router.get("")
async def list_skills(db: DBDep, user: UserDep, settings: SettingsDep) -> SkillList:
    """The skills a run started now would see, sorted by name."""
    shelf = await load_shelf(db, settings, user.id)
    listing = format_skills_for_prompt(shelf.skills, "read") if shelf.skills else ""
    return SkillList(
        skills_dir=str(settings.resolved_skills_dir.resolve()),
        # TS: a list comprehension, like skills.map(public)
        skills=[public(skill) for skill in shelf.skills],
        diagnostics=shelf.diagnostics,
        listing_tokens=len(listing) // CHARS_PER_TOKEN,
    )


@router.get("/{name}")
async def get_skill(name: str, db: DBDep, user: UserDep, settings: SettingsDep) -> SkillDetail:
    """One skill, read fresh: its instructions, prompt entry and files."""
    skill = await find_skill(db, settings, user.id, name)
    try:
        content = await asyncify(read_skill_body)(skill)
        files = await asyncify(list_skill_files)(skill)
    except (OSError, UnicodeDecodeError) as exc:
        # Removed or broken between the scan and the read.
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"Can't read skill '{name}': {exc}") from exc
    return SkillDetail(
        **public(skill).model_dump(), content=content, prompt_entry=format_skill_entry(skill), files=files
    )


# TS: `{path:path}` is a catch-all segment, like Next's [...path]: it keeps the slashes.
@router.get("/{name}/files/{path:path}")
async def get_skill_file(name: str, path: str, db: DBDep, user: UserDep, settings: SettingsDep) -> SkillFile:
    """A text file inside the skill's folder; 404 for anything outside it, missing, binary or over 1 MB."""
    skill = await find_skill(db, settings, user.id, name)
    try:
        content = await asyncify(read_skill_file)(skill, path)
    except (OSError, ValueError) as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(exc)) from exc
    return SkillFile(path=path, content=content)


# --- The caller's own skills (ADR-069 §3) -------------------------------------------------------------------------


def _description(value: str) -> str:
    """Trim a pasted description and refuse an empty one: it is all the model decides on."""
    value = value.strip()
    if not value:
        raise ValueError("Say when the agent should use this skill.")
    return value


def _body(value: str) -> str:
    """Trim the instructions and refuse empty ones: a skill must say something."""
    value = value.strip()
    if not value:
        raise ValueError("Write the instructions the agent follows.")
    return value


class SkillCreate(BaseModel):
    """A new skill of the caller's own."""

    # The same rule as a folder skill's name (ADR-016), anchored for the whole string.
    name: str = Field(pattern=rf"^{NAME_PATTERN.pattern}$", max_length=MAX_NAME_LENGTH)
    description: str = Field(max_length=MAX_DESCRIPTION_LENGTH)
    body: str = Field(max_length=MAX_BODY_CHARS)

    # TS: like zod's `.refine()` on one field; raising ValueError gives a 422 with the message.
    @field_validator("description")
    @classmethod
    def _check_description(cls, value: str) -> str:
        """Trimmed and not blank."""
        return _description(value)

    @field_validator("body")
    @classmethod
    def _check_body(cls, value: str) -> str:
        """Trimmed and not blank."""
        return _body(value)


class SkillUpdate(BaseModel):
    """Fields to change; unset ones stay. The name can't change (ADR-069 §1)."""

    description: str | None = Field(default=None, max_length=MAX_DESCRIPTION_LENGTH)
    body: str | None = Field(default=None, max_length=MAX_BODY_CHARS)

    @field_validator("description")
    @classmethod
    def _check_description(cls, value: str | None) -> str | None:
        """Trimmed and not blank, when sent."""
        return None if value is None else _description(value)

    @field_validator("body")
    @classmethod
    def _check_body(cls, value: str | None) -> str | None:
        """Trimmed and not blank, when sent."""
        return None if value is None else _body(value)


class SkillSaved(BaseModel):
    """One of the caller's own skills, as saved."""

    name: str
    description: str
    body: str
    created_at: datetime
    updated_at: datetime


def saved(row: SkillRow) -> SkillSaved:
    """The API's view of a skill row."""
    return SkillSaved(
        name=row.name,
        description=row.description,
        body=row.body,
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


async def built_in_names(settings: Settings) -> set[str]:
    """The names of the skills in the shared folder, rescanned now."""
    skills, _ = await asyncify(load_skills)(settings.resolved_skills_dir)
    return {skill.name for skill in skills}


async def owned_skill(db: AsyncSession, settings: Settings, user_id: str, name: str) -> SkillRow:
    """The caller's own skill with this name; 403 for a built-in, 404 for a missing one or another user's."""
    row = (await db.exec(select(SkillRow).where(SkillRow.user_id == user_id, SkillRow.name == name))).first()
    if row is not None:
        return row
    if name in await built_in_names(settings):
        raise HTTPException(status.HTTP_403_FORBIDDEN, f"'{name}' is a built-in skill: it comes with the app.")
    raise HTTPException(status.HTTP_404_NOT_FOUND, f"No skill named '{name}'.")


@router.post("", status_code=status.HTTP_201_CREATED)
async def create_skill(body: SkillCreate, db: DBDep, user: UserDep, settings: SettingsDep) -> SkillSaved:
    """Save a new skill; the caller's next run lists it. 409 for a taken name or the per-user limit."""
    if body.name in await built_in_names(settings):
        raise HTTPException(
            status.HTTP_409_CONFLICT, f"A built-in skill is already called '{body.name}'. Pick another name."
        )
    # Lock the user's row first, so a second save waits here and then counts this one (no check-then-act race).
    await db.exec(select(UserRow).where(UserRow.id == user.id).with_for_update())
    count = (await db.exec(select(func.count()).select_from(SkillRow).where(SkillRow.user_id == user.id))).one()
    if count >= MAX_USER_SKILLS:
        await db.rollback()
        raise HTTPException(
            status.HTTP_409_CONFLICT, f"You can have at most {MAX_USER_SKILLS} skills. Delete one to add another."
        )
    row = SkillRow(user_id=user.id, name=body.name, description=body.description, body=body.body)
    db.add(row)
    try:
        await db.commit()
    except IntegrityError as exc:
        # The unique `(user_id, name)` constraint: a double-submit, or a skill of that name made in another tab.
        await db.rollback()
        raise HTTPException(status.HTTP_409_CONFLICT, f"You already have a skill called '{body.name}'.") from exc
    await db.refresh(row)
    return saved(row)


@router.patch("/{name}")
async def update_skill(name: str, change: SkillUpdate, db: DBDep, user: UserDep, settings: SettingsDep) -> SkillSaved:
    """Change a skill's description or instructions; last write wins (one owner). 403 for a built-in."""
    row = await owned_skill(db, settings, user.id, name)
    # TS: `exclude_none` keeps only the fields the client sent, like a PATCH that skips undefined keys.
    for field, value in change.model_dump(exclude_none=True).items():
        setattr(row, field, value)
    row.updated_at = utcnow()
    db.add(row)
    await db.commit()
    await db.refresh(row)
    return saved(row)


@router.delete("/{name}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_skill(name: str, db: DBDep, user: UserDep, settings: SettingsDep) -> Response:
    """Delete a skill; agents granted it lose it from their next run. 403 for a built-in."""
    row = await owned_skill(db, settings, user.id, name)
    await db.delete(row)
    await db.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)
