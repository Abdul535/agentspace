"""Who speaks next in a group (ADR-110 §2): pure rules over its members and its messages, with no I/O.

The user's message opens a discussion. Round one is the members it `@`-mentions, or everyone. After that only a member
that a teammate `@`-mentioned speaks, one round later than the teammate. It ends when nobody is left to speak, and
pauses at a cap, so agents calling each other can't go on for ever. Nothing about the schedule is stored: a restart
works out the same next turn from the same messages.
"""

import re
import unicodedata
from collections.abc import Collection, Sequence
from dataclasses import dataclass
from typing import Literal

from agentspace.agent.messages import AgentMessage, GroupEventMessage, MemberTurnMessage
from agentspace.ai.messages import UserMessage

EVERYONE = frozenset({"all", "everyone"})
"""Handles that call every member."""
RESERVED = EVERYONE | {"user"}
"""Handles no member can have."""
MAX_HANDLE_CHARS = 40

UNFINISHED = frozenset({"stopped", "interrupted"})
"""Outcomes that leave the member owing its turn: only the end of the whole run cuts a turn off like this."""

# Fenced blocks (to the end when never closed), then inline code: an `@decorator` in code calls nobody.
CODE = re.compile(r"```.*?(?:```|\Z)|~~~.*?(?:~~~|\Z)|`[^`\n]*`", re.DOTALL)
# An `@handle` that isn't part of a word, an e-mail address, a path or a package name (`@types/node`).
# TS: `*+` never gives back what it matched (JS has no such thing), so `@types/node` can't match as `@type`.
MENTION = re.compile(r"(?<![\w.@/+-])@(\w[\w-]*+)(?!/\w)")
# `(pass)`, however the model dressed it up: bold, quoted as code, with a full stop.
PASS = re.compile(r"[\s*_`\"']*\(pass\)[\s*_`\"'.!]*", re.IGNORECASE)


# TS: frozen=True makes instances read-only, like Readonly<{ ... }>.
@dataclass(frozen=True)
class Member:
    """A member that can speak, as the rules see it. A list of them is in the group's speaking order."""

    id: str
    handle: str


@dataclass(frozen=True)
class Entry:
    """A message of the group's transcript and its position."""

    seq: int
    message: AgentMessage


@dataclass(frozen=True)
class Speak:
    """This member speaks next."""

    member: Member
    round: int
    named: bool = False
    """The user mentioned it by its handle, so it has to answer: `(pass)` won't do."""
    resumed: bool = False
    """Its last turn on this message was cut off, so it may have done part of the work."""
    waiting: tuple[str, ...] = ()
    """The ids of the members after it in line."""


@dataclass(frozen=True)
class Settled:
    """Nobody is left to speak."""


@dataclass(frozen=True)
class Paused:
    """Members are left to speak, but this message has had all the rounds or replies it may."""

    reason: Literal["rounds", "replies"]
    waiting: tuple[str, ...]
    """The ids of the members left waiting."""


# TS: type Next = Speak | Settled | Paused, told apart by class.
type Next = Speak | Settled | Paused


def handle_for(name: str, taken: Collection[str]) -> str:
    """The handle of a joining agent, made from its name (`Sales Writer` → `sales-writer`) and not in `taken`."""
    # TS: NFKC folds look-alikes (full-width letters, ligatures) into the plain ones people type.
    plain = unicodedata.normalize("NFKC", name).casefold()
    base = re.sub(r"[^\w]+", "-", plain).strip("-_")[:MAX_HANDLE_CHARS].strip("-_") or "agent"
    used = RESERVED | set(taken)
    if base not in used:
        return base
    number = 2
    while f"{base}-{number}" in used:
        number += 1
    return f"{base}-{number}"


def mentions(text: str) -> set[str]:
    """The handles `text` calls, in lower case, known or not; code is left out."""
    prose = CODE.sub(" ", text)
    # A trailing dash is punctuation ("@ada-"), never part of a handle.
    return {unicodedata.normalize("NFKC", found).casefold().rstrip("-_") for found in MENTION.findall(prose)}


def is_pass(text: str) -> bool:
    """Whether a reply says only that the member has nothing to add."""
    return PASS.fullmatch(text) is not None


def called(text: str, members: Sequence[Member]) -> list[Member]:
    """The members `text` calls, in the group's order."""
    handles = mentions(text)
    everyone = not EVERYONE.isdisjoint(handles)
    return [member for member in members if everyone or member.handle in handles]


@dataclass(frozen=True)
class _Discussion:
    """What the rules read of the messages since the user last spoke."""

    asked: tuple[str, ...]
    """The user's messages it answers: the last one, and any just before it that nobody had answered yet."""
    turns: tuple[MemberTurnMessage, ...]
    """The turns taken by members who had read those messages, oldest first."""
    before_continue: tuple[MemberTurnMessage, ...]
    """Those of them from before the user's last Continue: they no longer count against the limits."""
    newcomers: frozenset[str]
    """Members who joined after the user spoke: they weren't asked."""


def _discussion(entries: Sequence[Entry]) -> _Discussion | None:
    """The current discussion; None before the user has said anything."""
    asked: list[Entry] = []
    answered = True
    for entry in entries:
        if isinstance(entry.message, UserMessage):
            # A second message sent before anyone answered adds to the first; after an answer it starts afresh.
            asked = [entry] if answered else [*asked, entry]
            answered = False
        elif isinstance(entry.message, MemberTurnMessage):
            answered = True
    if not asked:
        return None
    since = asked[-1].seq
    turns: list[MemberTurnMessage] = []
    continued = 0
    newcomers: set[str] = set()
    for entry in entries:
        match entry.message:
            # A turn that began before the user spoke answers the message before, wherever it was saved.
            case MemberTurnMessage() as turn if turn.seen >= since:
                turns.append(turn)
            case GroupEventMessage(event="continued") if entry.seq > since:
                continued = len(turns)
            case GroupEventMessage(event="joined", member_id=str(joined)) if entry.seq > since:
                newcomers.add(joined)
    texts = tuple(entry.message.text() for entry in asked if isinstance(entry.message, UserMessage))
    return _Discussion(texts, tuple(turns), tuple(turns[:continued]), frozenset(newcomers))


def is_paused(entries: Sequence[Entry]) -> bool:
    """Whether the group is waiting at a pause: nobody spoke or pressed Continue since. Agents may have come or gone."""
    for entry in reversed(entries):
        match entry.message:
            case GroupEventMessage(event="paused"):
                return True
            case GroupEventMessage(event="continued") | MemberTurnMessage() | UserMessage():
                return False
    return False


def _queue(members: Sequence[Member], talk: _Discussion) -> list[Speak]:
    """Everyone still to speak, in order, each with its round."""
    question = "\n\n".join(talk.asked)
    named = {member.id for member in called(question, members) if member.handle in mentions(question)}
    invited = called(question, members) or [m for m in members if m.id not in talk.newcomers]
    done: dict[str, int] = {}
    """Each member's last finished turn, by its place in `talk.turns`."""
    cut: set[str] = set()
    """Members whose latest turn was cut off."""
    for place, turn in enumerate(talk.turns):
        if turn.outcome in UNFINISHED:
            cut.add(turn.member_id)
        else:
            done[turn.member_id] = place
            cut.discard(turn.member_id)
    line = [Speak(m, 1, named=m.id in named, resumed=m.id in cut) for m in invited if m.id not in done]
    queued = {speak.member.id for speak in line}
    for place, turn in enumerate(talk.turns):
        if turn.outcome != "said":
            continue
        for member in called(turn.text, members):
            # A call counts until the member speaks after it. Calling yourself, or someone in line, adds nothing.
            if member.id == turn.member_id or member.id in queued or done.get(member.id, -1) > place:
                continue
            line.append(Speak(member, turn.round + 1, resumed=member.id in cut))
            queued.add(member.id)
    return line


def next_turn(members: Sequence[Member], entries: Sequence[Entry], *, max_rounds: int, max_replies: int) -> Next:
    """Who speaks next, or why nobody does.

    `members` can speak and are in the group's order. `entries` are the group's newest messages, oldest first, from
    the user's last message or earlier.
    """
    talk = _discussion(entries)
    if talk is None:
        return Settled()
    line = _queue(members, talk)
    if not line:
        return Settled()
    waiting = tuple(speak.member.id for speak in line)
    replies = sum(1 for turn in talk.turns[len(talk.before_continue) :] if turn.outcome == "said")
    if replies >= max_replies:
        return Paused("replies", waiting)
    # Continue gives another `max_rounds`, counted from the round it was pressed in.
    used = max((turn.round for turn in talk.before_continue), default=0)
    if line[0].round > used + max_rounds:
        return Paused("rounds", waiting)
    first = line[0]
    return Speak(first.member, first.round, named=first.named, resumed=first.resumed, waiting=waiting[1:])
