"""Where a chat keeps its frozen system prompt (ADR-099): the `session_prompts` row, one per chat."""

from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import async_sessionmaker
from sqlmodel.ext.asyncio.session import AsyncSession

from agentspace.agent.events import ContextFileNote
from agentspace.agent.frozen_prompt import FrozenPrompt
from agentspace.agent.messages import PromptState
from agentspace.session.models import SessionPromptRow, utcnow


class SessionPrompts:
    """One chat's `PromptStore`, each call on a connection of its own, held only for that one statement."""

    def __init__(self, db_factory: async_sessionmaker[AsyncSession], session_id: str) -> None:
        self.db_factory = db_factory
        self.session_id = session_id

    async def load(self) -> FrozenPrompt | None:
        """The chat's frozen prompt, or None before its first run."""
        async with self.db_factory() as db:
            row = await db.get(SessionPromptRow, self.session_id)
        if row is None:
            return None
        files = [ContextFileNote.model_validate(f) for f in row.context_files]
        state = PromptState.model_validate(row.state)
        return FrozenPrompt(id=row.prompt_id, key=row.key, text=row.text, context_files=files, state=state, at=row.at)

    async def save(self, prompt: FrozenPrompt) -> None:
        """Keep `prompt` for the chat; one statement, so two runs saving at once leave one whole prompt, the last."""
        values = {
            "prompt_id": prompt.id,
            "key": prompt.key,
            "text": prompt.text,
            "context_files": [f.model_dump() for f in prompt.context_files],
            "state": prompt.state.model_dump(),
            "at": prompt.at,
            "updated_at": utcnow(),
        }
        async with self.db_factory() as db:
            # TS: an upsert, like Drizzle's `.onConflictDoUpdate`. A chat deleted meanwhile fails its foreign key.
            statement = insert(SessionPromptRow).values(session_id=self.session_id, **values)
            await db.exec(statement.on_conflict_do_update(index_elements=["session_id"], set_=values))
            await db.commit()
