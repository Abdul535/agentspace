"""Session and transcript persistence on top of the SQLModel tables."""

from pydantic import TypeAdapter
from sqlalchemy import cast, delete, update
from sqlalchemy.dialects.postgresql import JSONB
from sqlmodel import col, select
from sqlmodel.ext.asyncio.session import AsyncSession

from agentspace.agent.approval import ApprovalMode
from agentspace.agent.messages import AgentMessage
from agentspace.agents.models import AgentRow
from agentspace.ai.messages import ThinkingLevel
from agentspace.session.models import MessageRow, SessionRow, utcnow

# Turns a stored JSON message back into the right message class by its `role` (app messages included, ADR-008).
# TS: like a zod schema for a union type (z.discriminatedUnion); .validate_python() is .parse().
message_adapter: TypeAdapter[AgentMessage] = TypeAdapter(AgentMessage)


class SessionStore:
    """Reads and writes one user's sessions and their transcripts. Every write commits, except an `append` the
    caller keeps in its own transaction (`commit=False`).

    Scoped to the user it was made for (ADR-025): it only finds, lists and creates
    that user's sessions, so a route can't forget the owner check.
    """

    def __init__(self, db: AsyncSession, user_id: str) -> None:
        self.db = db
        self.user_id = user_id

    async def create(
        self,
        *,
        provider: str,
        model: str,
        system_prompt: str,
        tools: list[str],
        thinking_level: ThinkingLevel = "off",
        title: str | None = None,
        agent: AgentRow | None = None,
    ) -> SessionRow:
        """Create and save a new, empty session; with `agent`, it runs as that custom agent (ADR-059)."""
        row = SessionRow(
            user_id=self.user_id,
            provider=provider,
            model=model,
            system_prompt=system_prompt,
            tools=tools,
            thinking_level=thinking_level,
            title=title,
            agent_id=agent.id if agent else None,
            agent_name=agent.name if agent else None,
        )
        self.db.add(row)
        await self.db.commit()  # TS: commits the transaction; nothing is written until then
        return row

    async def get(self, session_id: str) -> SessionRow | None:
        """The user's session with this id, or None, whether it doesn't exist or is someone else's."""
        result = await self.db.exec(
            select(SessionRow).where(SessionRow.id == session_id, SessionRow.user_id == self.user_id)
        )
        return result.first()

    async def list_all(self) -> list[SessionRow]:
        """The user's sessions not archived, most recently active first; subagents' sessions are left out (ADR-052)."""
        # TS: a query builder, like Drizzle's db.select().from(sessions).where(isNull(...)).orderBy(desc(...)).
        result = await self.db.exec(
            select(SessionRow)
            .where(
                SessionRow.user_id == self.user_id,
                col(SessionRow.archived_at).is_(None),
                col(SessionRow.parent_session_id).is_(None),
            )
            .order_by(col(SessionRow.updated_at).desc())
        )
        return list(result.all())

    async def set_model(self, session: SessionRow, model: str) -> SessionRow:
        """Switch the model the session's next runs use."""
        session.model = model
        self.db.add(session)
        await self.db.commit()
        return session

    async def set_thinking_level(self, session: SessionRow, level: ThinkingLevel) -> SessionRow:
        """Change how hard the model thinks on the session's next runs."""
        session.thinking_level = level
        self.db.add(session)
        await self.db.commit()
        return session

    async def set_agent(
        self, session: SessionRow, agent: AgentRow | None, *, model: str, system_prompt: str, tools: list[str]
    ) -> bool:
        """Make an empty chat run as `agent` (None: the default), with that agent's model, prompt and tools.

        One statement, conditional on the chat having no messages, so a first message racing the switch can't run
        under one agent and show under the other (ADR-059 §2). False when the chat had already started.
        """
        has_messages = select(MessageRow.id).where(MessageRow.session_id == session.id).exists()
        result = await self.db.exec(
            update(SessionRow)
            .where(col(SessionRow.id) == session.id, col(SessionRow.user_id) == self.user_id, ~has_messages)
            .values(
                agent_id=agent.id if agent else None,
                agent_name=agent.name if agent else None,
                model=model,
                system_prompt=system_prompt,
                tools=tools,
                updated_at=utcnow(),
            )
        )
        await self.db.commit()
        await self.db.refresh(session)
        return result.rowcount > 0

    async def set_title(self, session: SessionRow, title: str) -> SessionRow:
        """Name the session."""
        session.title = title
        self.db.add(session)
        await self.db.commit()
        return session

    async def allow_tool(self, session_id: str, tool: str) -> None:
        """Always allow `tool` on the session (ADR-039); one statement, so two runs or tabs can't drop each other's."""
        # TS: `||` appends to a JSONB array; `@>` (contains) keeps the name from being added twice.
        await self.db.exec(
            update(SessionRow)
            .where(col(SessionRow.id) == session_id, col(SessionRow.user_id) == self.user_id)
            .where(~col(SessionRow.allowed_tools).contains([tool]))
            .values(allowed_tools=col(SessionRow.allowed_tools).op("||")(cast([tool], JSONB)))
        )
        await self.db.commit()

    async def set_allowed_tools(self, session: SessionRow, tools: list[str]) -> SessionRow:
        """Replace the tools the session always allows; one left out asks again from the next run."""
        session.allowed_tools = tools
        self.db.add(session)
        await self.db.commit()
        return session

    async def set_approval_mode(self, session: SessionRow, mode: ApprovalMode) -> SessionRow:
        """Ask before risky tools, or let every call run without asking (ADR-063); the next run reads it."""
        session.approval_mode = mode
        session.updated_at = utcnow()
        self.db.add(session)
        await self.db.commit()
        return session

    async def archive(self, session: SessionRow) -> SessionRow:
        """Hide the session from the list; its transcript is kept."""
        session.archived_at = utcnow()
        self.db.add(session)
        await self.db.commit()
        return session

    async def messages(self, session_id: str) -> list[AgentMessage]:
        """A session's transcript, oldest message first; only called with the id of a session `get` found."""
        result = await self.db.exec(
            select(MessageRow).where(MessageRow.session_id == session_id).order_by(col(MessageRow.seq))
        )
        # TS: rows.map((row) => AgentMessage.parse(row.data))
        return [message_adapter.validate_python(row.data) for row in result.all()]

    async def append(self, session: SessionRow, message: AgentMessage, *, commit: bool = True) -> MessageRow:
        """Save a message after the session's last one and bump the session's `updated_at`.

        With `commit=False` it is only flushed: the caller's transaction commits it with the rest of its work, or
        rolls it back (queueing a run saves the prompt with the run's row, ADR-037 §3).
        """
        last = (
            await self.db.exec(
                select(MessageRow)
                .where(MessageRow.session_id == session.id)
                .order_by(col(MessageRow.seq).desc())
                .limit(1)
            )
        ).first()
        row = MessageRow(
            session_id=session.id,
            parent_id=last.id if last else None,  # TS: last ? last.id : null
            seq=last.seq + 1 if last else 0,
            role=message.role,
            data=message.model_dump(mode="json"),
        )
        session.updated_at = utcnow()
        self.db.add(row)
        self.db.add(session)
        if commit:
            await self.db.commit()
        else:
            # Sent but not committed, so the next `append` in the same transaction finds this one as the last.
            await self.db.flush()
        return row

    async def branch(self, source: SessionRow, keep: int, *, files_tree: str | None) -> SessionRow:
        """Save a new session with the source's settings and a copy of its first `keep` messages (ADR-054).

        The copies are new rows with a fresh `parent_id` chain and the same positions and JSON, so the branch
        never depends on the source again. One commit: the branch appears whole or not at all.
        """
        rows = (
            await self.db.exec(
                select(MessageRow)
                .where(MessageRow.session_id == source.id, col(MessageRow.seq) < keep)
                .order_by(col(MessageRow.seq))
            )
        ).all()
        title = f"Branch of {source.title or 'Untitled'}"
        branch = SessionRow(
            user_id=self.user_id,
            title=title[:80],
            provider=source.provider,
            model=source.model,
            system_prompt=source.system_prompt,
            tools=list(source.tools),
            thinking_level=source.thinking_level,
            branched_from_session_id=source.id,
            branched_from_message_id=rows[-1].id if rows else None,
            branched_at=keep,
            branch_files_tree=files_tree,
            # A branch runs as the same agent, or stays refused if it was deleted (ADR-059 §2).
            agent_id=source.agent_id,
            agent_name=source.agent_name,
        )
        self.db.add(branch)
        # The session first: its row and its messages' rows point at each other's tables.
        await self.db.flush()
        parent: str | None = None
        for row in rows:
            copy = MessageRow(
                session_id=branch.id,
                parent_id=parent,
                seq=row.seq,
                role=row.role,
                data=row.data,
                created_at=row.created_at,
            )
            self.db.add(copy)
            parent = copy.id
        await self.db.commit()
        return branch

    async def branches(self, session_id: str) -> list[SessionRow]:
        """The user's chats branched from this one and not archived, oldest first."""
        result = await self.db.exec(
            select(SessionRow)
            .where(
                SessionRow.user_id == self.user_id,
                SessionRow.branched_from_session_id == session_id,
                col(SessionRow.archived_at).is_(None),
            )
            .order_by(col(SessionRow.created_at))
        )
        return list(result.all())

    async def delete(self, session_id: str) -> None:
        """Delete the session and its transcript; only for a branch whose making failed halfway (ADR-054).

        By id: a refused queueing rolled this store's transaction back, which leaves its loaded rows unreadable.
        """
        await self.db.exec(
            delete(SessionRow).where(col(SessionRow.id) == session_id, col(SessionRow.user_id) == self.user_id)
        )
        await self.db.commit()
