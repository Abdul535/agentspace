"""Session and transcript persistence on top of the SQLModel tables."""

import base64
import hashlib
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from pydantic import TypeAdapter
from sqlalchemy import Boolean, ColumnElement, Integer, Text, cast, delete, func, insert, or_, text, tuple_, update
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm.attributes import set_committed_value
from sqlmodel import col, select
from sqlmodel.ext.asyncio.session import AsyncSession
from sqlmodel.sql.expression import Select

from agentspace.agent.approval import ApprovalMode
from agentspace.agent.compaction import build_context
from agentspace.agent.loop import can_continue
from agentspace.agent.messages import AgentMessage, PlaybookStepMessage, convert_to_llm
from agentspace.agent.tool_search import TOOL_SEARCH
from agentspace.agents.models import AgentRow
from agentspace.ai.messages import AssistantMessage, ThinkingLevel, UserMessage
from agentspace.ai.provider import prepare_transcript
from agentspace.blobs import forget_chat
from agentspace.session.images import save_images
from agentspace.session.models import (
    ACTIVE_STATUSES,
    MessageRow,
    RunRow,
    SessionKind,
    SessionPromptRow,
    SessionRow,
    new_message_id,
    utcnow,
)
from agentspace.tools.todo import TodoTool

# Turns a stored JSON message back into the right message class by its `role` (app messages included, ADR-008).
# TS: like a zod schema for a union type (z.discriminatedUnion); .validate_python() is .parse().
message_adapter: TypeAdapter[AgentMessage] = TypeAdapter(AgentMessage)

UNTITLED = "Untitled chat"
"""What the web app shows for a chat with no title. Searching it finds those chats, as when the sidebar searched the
chats it had loaded."""


READ_BATCH = 500
"""Messages read in one query when reading many, so no single result holds a whole long chat."""
TAIL = 50
"""Messages a stream's snapshot sends a browser that has none, or has fallen too far behind: one page's worth."""
CATCH_UP = 200
"""The most messages a snapshot sends to bring a browser up to date; further behind, it gets the newest `TAIL`."""
TAIL_TRIES = (20, 200)
"""How many of the newest messages `can_continue` reads before it reads the model's whole context."""
AGENT_MENTION = {"content": [{"type": "mention", "kind": "agent"}]}
"""JSON containment pattern of a prompt that `@`-mentions an agent (ADR-064)."""
# Sums the costs `sessionCost` in the web app shows (ADR-052, ADR-053) over the transcript's first `through` messages.
# Messages saved before a figure existed load it as its default (0, or false), as the message models do. In a group, a
# member's turn holds what it cost in the member's own chat (ADR-110).
USAGE = text(
    """
    SELECT
      coalesce(sum(CASE role WHEN 'assistant' THEN coalesce((data #>> '{usage,cost,total}')::float, 0)
                   WHEN 'member_turn' THEN coalesce((data #>> '{cost,total}')::float, 0)
                   ELSE (data #>> '{details,cost,total}')::float END) FILTER (WHERE seq >= :copied), 0) AS total,
      count(*) FILTER (WHERE seq >= :copied AND ((role = 'assistant' AND NOT coalesce((data ->> 'retried')::boolean,
        false)) OR (role = 'member_turn' AND data ->> 'outcome' = 'said'))) AS replies,
      count(*) FILTER (WHERE role = 'assistant' AND seq >= :copied AND coalesce((data ->> 'retried')::boolean, false))
        AS retried,
      count(*) FILTER (WHERE role = 'tool_result' AND seq >= :copied) AS subagents,
      coalesce(bool_or(CASE role WHEN 'assistant'
                       THEN NOT coalesce((data #>> '{usage,cost,from_provider}')::boolean, false)
                       WHEN 'member_turn' THEN coalesce((data #>> '{cost,estimated}')::boolean, false)
                       ELSE coalesce((data #>> '{details,cost,estimated}')::boolean, true) END)
                FILTER (WHERE seq >= :copied), false) AS estimated,
      coalesce(sum(coalesce((data #>> '{usage,cache_read}')::bigint, 0)) FILTER (WHERE role = 'assistant'
        AND seq >= :copied), 0) AS cache_read,
      coalesce(sum(coalesce((data #>> '{usage,cache_write}')::bigint, 0)) FILTER (WHERE role = 'assistant'
        AND seq >= :copied), 0) AS cache_write,
      coalesce(sum(coalesce((data #>> '{usage,cost,cache_saved}')::float, 0)) FILTER (WHERE role = 'assistant'
        AND seq >= :copied), 0) AS cache_saved,
      count(*) FILTER (WHERE role = 'assistant' AND seq < :copied AND NOT coalesce((data ->> 'retried')::boolean,
        false)) AS inherited
    FROM messages
    WHERE session_id = :session AND seq < :through AND (
      role IN ('assistant', 'member_turn')
      OR (role = 'tool_result' AND data ->> 'tool_name' = 'subagent'
          AND jsonb_typeof(data #> '{details,cost,total}') = 'number')
    )
    """
)


def _as_text(column: Any) -> Any:
    """A JSON column read as its text, for Pydantic to parse and check in one pass, or to send as it is."""
    return cast(column, Text)


def _field(name: str) -> ColumnElement[Any]:
    """A top-level field of a message's JSON, as text (`data ->> name`)."""
    return col(MessageRow.data).op("->>")(name)


def _role(role: str) -> ColumnElement[bool]:
    """Matches messages with this role."""
    return col(MessageRow.role) == role


def _first_step_of(run: str) -> ColumnElement[bool]:
    """Matches the first step of playbook run `run` (ADR-057)."""
    return (_field("run") == run) & (_field("index") == "0")


def _append_statement(
    message_id: str, session_id: str, role: str, data: dict[str, Any], now: datetime
) -> Select[str | None, int]:
    """One statement that saves a message after its chat's last one and moves the chat's `updated_at` to `now`.

    Reading the last message, writing the new one and bumping the chat were three statements, each a round trip (two
    on the transaction pooler, ADR-081); as one they cost one. Returns the new message's `parent_id` and `seq`.
    """
    # TS: a CTE (`WITH last AS (...)`) names a subquery for the rest of the statement, like a `const` inside one SQL.
    last = (
        select(MessageRow.id, MessageRow.seq)
        .where(MessageRow.session_id == session_id)
        .order_by(col(MessageRow.seq).desc())
        .limit(1)
        .cte("last")
    )
    # Read as single values: an empty chat has no `last` row, so they are NULL and the first message gets seq 0.
    saved = (
        insert(MessageRow)
        .values(
            id=message_id,
            session_id=session_id,
            parent_id=select(last.c.id).scalar_subquery(),
            seq=func.coalesce(select(last.c.seq).scalar_subquery() + 1, 0),
            role=role,
            data=data,
            created_at=now,
        )
        # TS: RETURNING hands back columns of the written row, as Prisma's `create` resolves to the new record.
        .returning(col(MessageRow.parent_id), col(MessageRow.seq))
        .cte("saved")
    )
    touched = update(SessionRow).where(col(SessionRow.id) == session_id).values(updated_at=now).cte("touched")
    # Postgres runs every write in a WITH whether the query reads it or not; SQLAlchemy only writes out the CTEs the
    # query reads, so `add_cte` names this one.
    return select(saved.c.parent_id, saved.c.seq).add_cte(touched)


# TS: frozen=True makes instances read-only, like Readonly<T>.
@dataclass(frozen=True)
class Tail:
    """The newest part of a transcript: its messages and the position of the first."""

    start: int
    messages: list[AgentMessage]


@dataclass(frozen=True)
class RunHistory:
    """What a run reads of its chat's transcript (ADR-077), by `SessionStore.history`."""

    start: int
    """The transcript position of `messages[0]`."""
    messages: list[AgentMessage]
    """The transcript from `start` on: the model's context, from the messages the latest summary keeps, and on."""
    earlier: list[AgentMessage]
    """Messages before `start` the run still reads, oldest first: the tools `tool_search` loaded (ADR-048), prompts
    mentioning an agent (ADR-064), and the first step of the playbook it follows (ADR-057)."""


@dataclass(frozen=True)
class Usage:
    """What a chat's replies cost, as the chat page shows it (`sessionCost` in the web app), summed by the database."""

    through: int
    """How many messages it sums, the transcript's length then: the page adds the cost of those after."""
    total: float
    """Dollars, its subagents' included (ADR-052); estimated in part when `estimated`."""
    replies: int
    retried: int
    """Failed tries that were tried again (ADR-049)."""
    subagents: int
    estimated: bool
    cache_read: int
    cache_write: int
    cache_saved: float
    inherited: int
    """Replies copied into a branch, paid for in the chat it came from (ADR-054); not in the sums above."""


@dataclass(frozen=True)
class ReplyTotals:
    """Every reply of a transcript's first messages, summed by the database: an export's header (ADR-043)."""

    replies: int
    total: float
    """Dollars over every reply, tries that were tried again included; subagents' costs not."""
    estimated: bool
    """Some reply's cost is an estimate, not the provider's bill (ADR-019)."""


# The sums of `session.export.total_cost`, done by the database over the transcript's first `through` messages, so an
# export can write its header before it reads them. A figure a message lacks counts as its model's default.
REPLY_TOTALS = text(
    """
    SELECT
      count(*) FILTER (WHERE role = 'assistant' OR data ->> 'outcome' = 'said') AS replies,
      coalesce(sum(coalesce((data #>> CASE role WHEN 'assistant' THEN '{usage,cost,total}'::text[]
        ELSE '{cost,total}'::text[] END)::float, 0)), 0) AS total,
      coalesce(bool_or(CASE role WHEN 'assistant'
        THEN NOT coalesce((data #>> '{usage,cost,from_provider}')::boolean, false)
        ELSE coalesce((data #>> '{cost,estimated}')::boolean, false) END), false) AS estimated
    FROM messages
    WHERE session_id = :session AND seq < :through AND role IN ('assistant', 'member_turn')
    """
)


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
    kind: SessionKind
    """`chat` or `group` (ADR-110); members' own chats aren't listed."""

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
        approval_mode: ApprovalMode = "ask",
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
            approval_mode=approval_mode,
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
        """The user's chats the list shows: not archived, and not a subagent's (ADR-052) or a group member's (ADR-110).
        The `sessions_listed` index holds exactly these, by activity."""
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
        # `add_columns`: SQLModel types `select` for at most four columns.
        columns = select(SessionRow.id, SessionRow.title, SessionRow.updated_at, SessionRow.branched_at)
        query: Any = columns.add_columns(col(SessionRow.kind)).where(*self._listed())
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

    # Every read of messages below takes only the session id of a session `get` found: the caller checked the owner.

    async def length(self, session_id: str) -> int:
        """How many messages the transcript holds, which is also the position the next one gets: one index lookup."""
        last = (await self.db.exec(select(func.max(MessageRow.seq)).where(MessageRow.session_id == session_id))).one()
        return last + 1 if last is not None else 0

    async def messages(self, session_id: str, *, start: int = 0, end: int | None = None) -> list[AgentMessage]:
        """The transcript from position `start` up to `end` (to its end by default), oldest first.

        Read `READ_BATCH` rows at a time. All of it only for rare work over a whole chat, such as an export; the
        chat page and runs read `page`, `since` and `history`, whose cost doesn't grow with the chat (ADR-077).
        """
        messages: list[AgentMessage] = []
        position = start
        while end is None or position < end:
            query = select(MessageRow.seq, _as_text(MessageRow.data)).where(
                MessageRow.session_id == session_id, col(MessageRow.seq) >= position
            )
            if end is not None:
                query = query.where(col(MessageRow.seq) < end)
            rows = (await self.db.exec(query.order_by(col(MessageRow.seq)).limit(READ_BATCH))).all()
            # TS: rows.map(([, json]) => AgentMessage.parse(JSON.parse(json))), parsed and checked in one pass.
            messages.extend(message_adapter.validate_json(data) for _, data in rows)
            if len(rows) < READ_BATCH:
                break
            position = rows[-1][0] + 1
        return messages

    async def page(self, session_id: str, *, before: int | None, limit: int) -> list[tuple[int, str]]:
        """Up to `limit` messages before position `before` (the newest when None), newest first: each position and
        its JSON as stored.

        Not parsed: it was checked when it was saved, so a page goes to the browser as it is (ADR-077).
        """
        query = select(MessageRow.seq, _as_text(MessageRow.data)).where(MessageRow.session_id == session_id)
        if before is not None:
            query = query.where(col(MessageRow.seq) < before)
        rows = await self.db.exec(query.order_by(col(MessageRow.seq).desc()).limit(limit))
        return [(seq, data) for seq, data in rows.all()]

    async def since(self, session_id: str, after: int | None, *, end: int | None = None) -> Tail:
        """The messages a browser that has the transcript up to position `after` lacks, up to `end` (by default the
        transcript's end), for a stream's snapshot (ADR-077).

        Without `after`, or with one more than `CATCH_UP` messages behind, only the newest `TAIL` messages: the
        snapshot's `start` tells the browser it lacks those before them.
        """
        if end is None:
            end = await self.length(session_id)
        start = after + 1 if after is not None else 0
        if after is None or end - start > CATCH_UP:
            start = max(0, end - TAIL)
        messages = await self.messages(session_id, start=start, end=end) if start < end else []
        return Tail(start=start, messages=messages)

    async def history(self, session_id: str, *, playbook: bool = False) -> RunHistory:
        """What a run of the session reads (ADR-077): the model's context and everything after it (ADR-009), and the
        older messages it still looks at; never the whole transcript of a compacted chat.

        `playbook`: the run follows a playbook (ADR-057), so it reads from the latest step on, even when a summary
        came after it, and the step that holds the plan.
        """
        start = await self._context_start(session_id)
        step = await self._latest_seq(session_id, "playbook_step") if playbook else None
        if step is not None:
            start = min(start, step)
        messages = await self.messages(session_id, start=start)
        run: str | None = None
        if step is not None and isinstance(latest := messages[step - start], PlaybookStepMessage):
            run = latest.run
        earlier = await self._earlier(session_id, start, run) if start > 0 else []
        return RunHistory(start=start, messages=messages, earlier=earlier)

    async def can_continue(self, session_id: str) -> bool:
        """`agent.loop.can_continue` on what the model would read of the transcript, from its newest messages.

        What the model is sent ends with the last prompt or reply and what follows it, so the newest messages from
        such a message on answer it. Only when they hold none, or reach back to the latest summary, is the model's
        whole context read.
        """
        summary = await self._latest_seq(session_id, "compaction_summary")
        for size in TAIL_TRIES:
            rows = list(reversed(await self.page(session_id, before=None, limit=size)))
            if not rows or (summary is not None and rows[0][0] <= summary):
                break
            tail = [message_adapter.validate_json(data) for _, data in rows]
            # A prompt or a reply starts the model's next round of tool calls, so nothing before it changes the end.
            first = next((i for i, m in enumerate(tail) if isinstance(m, UserMessage | AssistantMessage)), None)
            if first is not None and (sent := prepare_transcript(convert_to_llm(tail[first:]))):
                return not isinstance(sent[-1], AssistantMessage)
            if len(rows) < size:
                break
        history = await self.history(session_id)
        return can_continue(build_context(history.messages))

    async def anchors(self, session_id: str) -> list[tuple[int, AgentMessage]]:
        """The messages the chat page reads whichever part of the transcript it shows (ADR-077), with their positions,
        oldest first: the agent's latest to-do list and its latest accepted one, and the playbook still being
        followed (its current step and the first, which holds the plan)."""
        found: dict[int, str] = {}
        todo = TodoTool.name
        for accepted in (False, True):
            if (row := await self._latest_tool_result(session_id, todo, accepted=accepted)) is not None:
                found[row[0]] = row[1]
        step = await self._latest_row(session_id, "playbook_step")
        user = await self._latest_seq(session_id, "user")
        if step is not None and (user is None or user < step[0]):
            found[step[0]] = step[1]
            current = message_adapter.validate_json(step[1])
            if isinstance(current, PlaybookStepMessage) and (first := await self._first_step(session_id, current.run)):
                found[first[0]] = first[1]
        return [(seq, message_adapter.validate_json(found[seq])) for seq in sorted(found)]

    async def usage(self, session_id: str, *, copied: int) -> Usage:
        """What the chat's replies cost so far, summed by the database: the chat page shows it without loading them.

        `copied`: the branch's messages copied from the chat it came from (ADR-054), paid for there, so only counted.
        """
        through = await self.length(session_id)
        connection = await self.db.connection()
        result = await connection.execute(USAGE, {"session": session_id, "copied": copied, "through": through})
        return Usage(through=through, **result.one()._asdict())

    async def reply_totals(self, session_id: str, *, through: int) -> ReplyTotals:
        """How many replies the transcript's first `through` messages hold and what they cost, without reading them."""
        connection = await self.db.connection()
        result = await connection.execute(REPLY_TOTALS, {"session": session_id, "through": through})
        return ReplyTotals(**result.one()._asdict())

    async def _context_start(self, session_id: str) -> int:
        """Where the model's context starts: the first message the latest summary keeps, or 0 with no summary."""
        kept_from = col(MessageRow.seq) - func.coalesce(cast(_field("kept"), Integer), 0)
        start = (
            await self.db.exec(
                select(kept_from)
                .where(MessageRow.session_id == session_id, _role("compaction_summary"))
                .order_by(col(MessageRow.seq).desc())
                .limit(1)
            )
        ).first()
        return max(0, start) if start is not None else 0

    async def _latest_row(self, session_id: str, role: str) -> tuple[int, str] | None:
        """The position and JSON of the newest message with this role."""
        row = (
            await self.db.exec(
                select(MessageRow.seq, _as_text(MessageRow.data))
                .where(MessageRow.session_id == session_id, _role(role))
                .order_by(col(MessageRow.seq).desc())
                .limit(1)
            )
        ).first()
        return (row[0], row[1]) if row is not None else None

    async def _latest_seq(self, session_id: str, role: str) -> int | None:
        """The position of the newest message with this role."""
        return (
            await self.db.exec(
                select(MessageRow.seq)
                .where(MessageRow.session_id == session_id, _role(role))
                .order_by(col(MessageRow.seq).desc())
                .limit(1)
            )
        ).first()

    async def _latest_tool_result(self, session_id: str, tool: str, *, accepted: bool) -> tuple[int, str] | None:
        """The position and JSON of the tool's newest result; with `accepted`, its newest that isn't an error."""
        query = select(MessageRow.seq, _as_text(MessageRow.data)).where(
            MessageRow.session_id == session_id, _role("tool_result"), _field("tool_name") == tool
        )
        if accepted:
            query = query.where(func.coalesce(cast(_field("is_error"), Boolean), False).is_(False))
        row = (await self.db.exec(query.order_by(col(MessageRow.seq).desc()).limit(1))).first()
        return (row[0], row[1]) if row is not None else None

    async def _first_step(self, session_id: str, run: str) -> tuple[int, str] | None:
        """The position and JSON of the first step of playbook run `run`, which holds its plan (ADR-057)."""
        row = (
            await self.db.exec(
                select(MessageRow.seq, _as_text(MessageRow.data))
                .where(MessageRow.session_id == session_id, _role("playbook_step"), _first_step_of(run))
                .order_by(col(MessageRow.seq))
                .limit(1)
            )
        ).first()
        return (row[0], row[1]) if row is not None else None

    async def _earlier(self, session_id: str, start: int, run: str | None) -> list[AgentMessage]:
        """The messages before position `start` a run still reads: what `tool_search` loaded (ADR-048), prompts
        that mention an agent (ADR-064), and the first step of playbook run `run` (ADR-057)."""
        wanted = [
            _role("tool_result") & (_field("tool_name") == TOOL_SEARCH),
            _role("user") & col(MessageRow.data).contains(AGENT_MENTION),
        ]
        if run is not None:
            wanted.append(_role("playbook_step") & _first_step_of(run))
        rows = await self.db.exec(
            select(_as_text(MessageRow.data))
            .where(MessageRow.session_id == session_id, col(MessageRow.seq) < start, or_(*wanted))
            .order_by(col(MessageRow.seq))
        )
        return [message_adapter.validate_json(data) for data in rows.all()]

    async def append(self, session: SessionRow, message: AgentMessage, *, commit: bool = True) -> MessageRow:
        """Save a message after the session's last one and bump the session's `updated_at`.

        Its inline images are stored apart first (ADR-077): the row holds their ids, the message in memory keeps the
        bytes too. With `commit=False` it is written but not committed: the caller's transaction commits it with the
        rest of its work, or rolls it back (queueing a run saves the prompt with the run's row, ADR-037 §3).

        Returns the saved row built in memory: the DB session doesn't track it, so don't `add` it or expect a later
        query in the same session to hand back this object.

        One statement (`_append_statement`). Two writers at once both take the next `seq`: the unique
        `(session_id, seq)` index makes the second wait for the first, then refuses it with an `IntegrityError`.
        """
        await save_images(self.db, user_id=session.user_id, session_id=session.id, message=message)
        # Written first, without leaning on autoflush: the image rows just added, and a new chat's own row that its
        # first message points at (`start_child`). With nothing pending this sends nothing.
        await self.db.flush()
        message_id = new_message_id()
        data = message.model_dump(mode="json")
        now = utcnow()
        parent_id, seq = (await self.db.exec(_append_statement(message_id, session.id, message.role, data, now))).one()
        row = MessageRow(
            id=message_id,
            session_id=session.id,
            parent_id=parent_id,
            seq=seq,
            role=message.role,
            data=data,
            created_at=now,
        )
        # The statement already wrote it: set as if read back, since a plain assignment would send an UPDATE again.
        set_committed_value(session, "updated_at", now)
        if commit:
            await self.db.commit()
        return row

    async def branch(self, source: SessionRow, keep: int, *, files_tree: str | None) -> SessionRow:
        """Save a new session with the source's settings and a copy of its first `keep` messages (ADR-054).

        The copies are new rows with a fresh `parent_id` chain and the same positions and JSON, so the branch
        never depends on the source again, except for stored images: the copies share them by id (ADR-077). One
        commit: the branch appears whole or not at all.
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
        # The source's frozen prompt too (ADR-099): built for the same history, it keeps the branch's prompt cache
        # warm. One built after a compaction past `keep` has another key, so the branch's first run builds anew.
        prompt = await self.db.get(SessionPromptRow, source.id)
        if prompt is not None:
            self.db.add(
                SessionPromptRow(
                    session_id=branch.id,
                    prompt_id=prompt.prompt_id,
                    key=prompt.key,
                    text=prompt.text,
                    context_files=prompt.context_files,
                    state=prompt.state,
                    at=prompt.at,
                )
            )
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

        By id: a refused queueing rolled this store's transaction back, which leaves its loaded rows unreadable. Its
        rows' bytes in the file store go after the commit (ADR-086); a branch's copied messages share the source's
        pictures, which stay in the source's folder.
        """
        await self.db.exec(
            delete(SessionRow).where(col(SessionRow.id) == session_id, col(SessionRow.user_id) == self.user_id)
        )
        await self.db.commit()
        await forget_chat(self.db, self.user_id, session_id)
