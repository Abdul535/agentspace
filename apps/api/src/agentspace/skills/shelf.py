"""A user's skill shelf (ADR-069 §2): the built-in folder skills plus their own, each own one written out as a file.

Everything downstream (the prompt's `<location>`, read roots, the sandbox copy, `@` mentions, `/skill:`) works on
files, so a saved skill becomes a normal `SKILL.md` under `data_dir/user-skills/<user_id>/<name>/` when it is loaded.
The database is the truth; those files are a cache any machine rebuilds on its next load.
"""

import logging
import os
import uuid
from dataclasses import dataclass
from pathlib import Path

import yaml
from asyncer import asyncify
from sqlmodel import col, select
from sqlmodel.ext.asyncio.session import AsyncSession

from agentspace.agent.skills import SKILL_FILE, Skill, load_skills
from agentspace.config import Settings
from agentspace.skills.models import SkillRow

logger = logging.getLogger(__name__)

USER_SKILLS_DIR = "user-skills"
"""The folder in `data_dir` that holds each user's skill files."""


@dataclass(frozen=True)
class Shelf:
    """Every skill one user's runs see, sorted by name, plus problems with the ones left out."""

    skills: list[Skill]
    diagnostics: list[str]

    def find(self, name: str) -> Skill | None:
        """The skill with this name, or None."""
        # TS: `next(<generator>, None)` is like `skills.find((s) => s.name === name) ?? null`.
        return next((skill for skill in self.skills if skill.name == name), None)


# TS: a frozen dataclass is a readonly record; this one carries a row's text to a worker thread, away from the ORM.
@dataclass(frozen=True)
class _Saved:
    """A saved skill's parts, copied off its row."""

    name: str
    description: str
    body: str


async def load_shelf(db: AsyncSession, settings: Settings, user_id: str) -> Shelf:
    """The built-in skills plus the user's own; the user's wins a name clash, with a diagnostic saying so."""
    rows = await db.exec(select(SkillRow).where(SkillRow.user_id == user_id).order_by(col(SkillRow.name)))
    # TS: a list comprehension, like rows.map(...)
    saved = [_Saved(row.name, row.description, row.body) for row in rows.all()]
    folder = settings.data_dir / USER_SKILLS_DIR / user_id
    # Disk work runs on a worker thread, so the event loop keeps serving other requests.
    built_in, diagnostics = await asyncify(load_skills)(settings.resolved_skills_dir)
    own, problems = await asyncify(_write_out)(saved, folder)
    names = {skill.name for skill in own}
    for skill in built_in:
        if skill.name in names:
            diagnostics.append(f"The built-in skill '{skill.name}' is hidden by your own skill with the same name.")
    kept = [skill for skill in built_in if skill.name not in names]
    return Shelf(skills=sorted([*kept, *own], key=lambda skill: skill.name), diagnostics=[*diagnostics, *problems])


def skill_file_text(name: str, description: str, body: str) -> str:
    """A saved skill as a `SKILL.md`: YAML frontmatter with its name and description, then its instructions."""
    # safe_dump quotes whatever needs it (a colon, a leading dash), so any description round-trips.
    meta = yaml.safe_dump({"name": name, "description": description}, allow_unicode=True, sort_keys=False, width=10**6)
    return f"---\n{meta}---\n\n{body.strip()}\n"


def _write_out(saved: list[_Saved], folder: Path) -> tuple[list[Skill], list[str]]:
    """Each saved skill as a file in `folder`, rewritten only when its text changed; a failed write is a diagnostic."""
    skills: list[Skill] = []
    problems: list[str] = []
    for item in saved:
        text = skill_file_text(item.name, item.description, item.body)
        path = folder / item.name / SKILL_FILE
        try:
            _write_if_changed(path, text, folder)
        except OSError as exc:
            logger.warning("skills: can't write %s: %s", path, exc)
            problems.append(f"Your skill '{item.name}' couldn't be loaded for this run ({exc.strerror or exc}).")
            continue
        resolved = path.resolve()
        skills.append(
            Skill(
                name=item.name,
                description=item.description,
                file_path=resolved,
                base_dir=resolved.parent,
                size=len(text),
                source="user",
            )
        )
    return skills, problems


def _write_if_changed(path: Path, text: str, folder: Path) -> None:
    """Make `path` hold `text`. A reader at the same moment sees the old file or the new one, never half of one."""
    try:
        if path.read_text(encoding="utf-8") == text:
            return
    except FileNotFoundError:
        pass
    path.parent.mkdir(parents=True, exist_ok=True)
    # Written beside the skill folders, not in one, so a sandbox copy of the folder never picks up a half-written file.
    temp = folder / f".{uuid.uuid4().hex}.tmp"
    try:
        temp.write_text(text, encoding="utf-8")
        # An atomic rename on one file system: two loads at once both end with the same complete file.
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)
