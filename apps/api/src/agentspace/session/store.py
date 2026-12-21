"""Session and transcript persistence on top of the SQLModel tables."""

import base64
import hashlib
from dataclasses import dataclass
from datetime import datetime

from pydantic import TypeAdapter
from sqlalchemy import ColumnElement, cast, delete, func, text, tuple_, update
from sqlalchemy.dialects.postgresql import JSONB
from sqlmodel import col, select
from sqlmodel.ext.asyncio.session import AsyncSession

from agentspace.agent.approval import ApprovalMode
from agentspace.agent.messages import AgentMessage
from agentspace.agents.models import AgentRow
from agentspace.ai.messages import ThinkingLevel
from agentspace.session.models import ACTIVE_STATUSES, MessageRow, RunRow, SessionRow, utcnow

# Turns a stored JSON message back into the right message class by its `role` (app messages included, ADR-008).
# TS: like a zod schema for a union type (z.discriminatedUnion); .validate_python() is .parse().
message_adapter: TypeAdapter[AgentMessage] = TypeAdapter(AgentMessage)

UNTITLED = "Untitled chat"
"""What the web app shows for a chat with no title. Searching it finds those chats, as when the sidebar searched the
chats it had loaded."""


class BadCursorError(ValueError):
    """A list cursor that `SessionStore.list_page` didn't hand out: made up, cut short, or from an older format."""


# TS: frozen=True makes instances read-only, like Readonly<T>.
@dataclass(frozen=True)
class ListedSession:
    """A chat as the list shows it (ADR-076): its row, without the transcript, prompt or tools."""

    id: str
    title: str | None
    updated_at: datetime
    branched_at: int | None
    """Not None for a branch (ADR-054)."""

    @property  # TS: a getter: `chat.cursor`, no call
    def cursor(self) -> str:
        """The opaque place just after this chat in the list, to ask for the chats after it."""
        raw = f"{self.updated_at.isoformat()}|{self.id}".encode()
        return base64.urlsafe_b64encode(raw).decode().rstrip("=")


@dataclass(frozen=True)
class ListStatus:
    """What a list's viewer polls while runs go on (ADR-076): it changes as runs start, wait and end."""

    running: list[str]
    """The user's chats with a run queued or going."""
    awaiting_approval: list[str]
    """Those of them whose run waits for the user to allow or deny a tool call (ADR-039)."""
    list_version: str
    """Changes whenever the list's chats, names or order may have: a chat made, archived, named or written to while
    no run holds it, or a run starting or ending. A running chat's own messages leave it as it is."""


def _position(cursor: str) -> tuple[datetime, str]:
    """Where `cursor` points: the activity time and id of the chat it follows. `BadCursorError` if it isn't one."""
    try:
        # Strict: `urlsafe_b64decode` alone would skip characters outside the alphabet and decode what's left.
        padded = cursor + "=" * (-len(cursor) % 4)
        stamp, session_id = base64.b64decode(padded, altchars=b"-_", validate=True).decode().split("|")
        at = datetime.fromisoformat(stamp)
    # Bad base64 (binascii.Error), bytes that aren't text, a missing or extra `|` and a bad time are all ValueErrors.
    except ValueError as exc:
        raise BadCursorError(cursor) from exc
    if at.tzinfo is None or not session_id:
        raise BadCursorError(cursor)
    return at, session_id


def _like_pattern(search: str) -> str:
    """An ILIKE pattern finding `search` anywhere, its `%`, `_` and `\\` taken literally."""
    escaped = search.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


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

    def _listed(self) -> tuple[ColumnElement[bool], ...]:
        """The user's chats the list shows: not archived, and not a subagent's (ADR-052). The `sessions_listed` index
        holds exactly these, by activity."""
        return (
            col(SessionRow.user_id) == self.user_id,
            col(SessionRow.archived_at).is_(None),
            col(SessionRow.parent_session_id).is_(None),
        )

    async def list_page(self, *, cursor: str | None = None, limit: int, search: str = "") -> list[ListedSession]:
        """Up to `limit` of the user's listed chats, the most recently active first (ADR-076).

        `cursor` is the `cursor` of the last chat of the page before; the page starts after it, even if that chat has
        since been archived. `search` keeps the chats whose title, as the web app shows it, holds it, in any case.
        Raises `BadCursorError` for a cursor this store didn't hand out.
        """
        # TS: a query builder, like Drizzle's db.select({ ... }).from(sessions).where(...).orderBy(desc(...)).limit(n).
        # Only the row's own columns: the old list loaded every chat's system prompt and tools too.
        query = select(SessionRow.id, SessionRow.title, SessionRow.updated_at, SessionRow.branched_at).where(
            *self._listed()
        )
        if cursor is not None:
            at, after_id = _position(cursor)
            # By (activity, id) pairs, as the index orders them: chats active at the same instant each come once.
            query = query.where(tuple_(col(SessionRow.updated_at), col(SessionRow.id)) < tuple_(at, after_id))
        if words := search.strip():  # TS: `:=` assigns and tests at once
            # shortcut: scans the user's chats in order, filtering by title; add a pg_trgm index if users reach
            # tens of thousands of chats and searching them gets slow.
            shown = func.coalesce(col(SessionRow.title), UNTITLED)
            query = query.where(shown.ilike(_like_pattern(words), escape="\\"))
        ordered = query.order_by(col(SessionRow.updated_at).desc(), col(SessionRow.id).desc()).limit(limit)
        rows = (await self.db.exec(ordered)).all()
        # TS: rows.map(([id, title, updatedAt, branchedAt]) => new ListedSession(...))
        return [ListedSession(*row) for row in rows]

    async def list_status(self) -> ListStatus:
        """Which of the user's chats run or wait for their approval, and the list's version (ADR-076).

        One statement of index lookups, the same cost however many chats the user has: polled every few seconds by
        every open tab while something runs.
        """
        active = text(ACTIVE_STATUSES)
        # Only the listed chats' runs: a subagent's chat has a run of its own, which flags its parent's (ADR-052).
        runs = (
            select(
                func.array_agg(RunRow.session_id).label("running"),
                func.array_agg(RunRow.session_id).filter(col(RunRow.awaiting_approval)).label("waiting"),
            )
            .join(SessionRow, col(SessionRow.id) == col(RunRow.session_id))
            .where(col(RunRow.user_id) == self.user_id, active, *self._listed())
            .subquery()
        )
        # A running chat's activity moves on with every message its run saves: left out until the run ends.
        has_run = select(RunRow.id).where(col(RunRow.session_id) == col(SessionRow.id), active).exists()
        newest = (
            select(SessionRow.updated_at)
            .where(*self._listed(), ~has_run)
            .order_by(col(SessionRow.updated_at).desc(), col(SessionRow.id).desc())
            .limit(1)
        )
        archived = select(func.max(SessionRow.archived_at)).where(
            col(SessionRow.user_id) == self.user_id, col(SessionRow.archived_at).is_not(None)
        )
        query = select(runs.c.running, runs.c.waiting, newest.scalar_subquery(), archived.scalar_subquery())
        running_ids, waiting_ids, newest_at, archived_at = (await self.db.exec(query)).one()
        # Sorted, so the same chats always read the same; `or []`: array_agg of no rows is NULL.
        running_ids, waiting_ids = sorted(running_ids or []), sorted(waiting_ids or [])
        seen = f"{newest_at.isoformat() if newest_at else ''}|{archived_at.isoformat() if archived_at else ''}|"
        version = hashlib.blake2b((seen + ",".join(running_ids)).encode(), digest_size=8).hexdigest()
        return ListStatus(running=running_ids, awaiting_approval=waiting_ids, list_version=version)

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
        """Name the session; that counts as activity, so other tabs' lists see the name (ADR-076)."""
        session.title = title
        # A quick run can end before its first prompt names the chat: without this, the list's version wouldn't move.
        session.updated_at = utcnow()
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
