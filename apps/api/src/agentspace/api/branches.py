"""HTTP route for branching (ADR-054): a new chat from any message of another, with the files of that point."""

from fastapi import APIRouter, HTTPException, status
from pydantic import BaseModel, Field

from agentspace.agent.messages import NoticeMessage
from agentspace.api.deps import ProviderLookupDep, RunsDep, SessionRowDep, StoreDep, queue_run, runnable_session
from agentspace.api.sessions import MessageCreate, SessionPublic, is_running, prompt_message, public
from agentspace.branching.plan import branch_point, files_at
from agentspace.undo.store import session_snapshots

router = APIRouter(prefix="/sessions", tags=["sessions"])

BUSY = "Wait for the agent to finish, then branch."


class BranchCreate(BaseModel):
    """Where to branch: how many messages to copy, and for "edit and resend" the message to send instead."""

    keep: int = Field(ge=0)
    """How many of the chat's messages the branch copies: `i + 1` branches from message `i`, keeping it.
    Grown over tool results, so a tool call is never cut from its answer. 0 only with `prompt`."""
    prompt: MessageCreate | None = None
    """Edit and resend: saved as the branch's first new message after the copied ones, and answered."""


@router.post(
    "/{session_id}/branches",
    status_code=status.HTTP_201_CREATED,
    responses={409: {"description": "A run is going on the chat (or no API key, with `prompt`)."}},
)
async def create_branch(
    body: BranchCreate, session: SessionRowDep, store: StoreDep, runs: RunsDep, lookup: ProviderLookupDep
) -> SessionPublic:
    """Make a new chat with this one's first `keep` messages and the files they had (ADR-054).

    If there are files to copy, or a `prompt`, the new chat starts a run that copies the files and then answers
    the prompt: open it and watch `GET .../events`. 409 while this chat runs, 422 for a bad `keep`.
    """
    if session.parent_session_id is not None:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT, "A subagent's chat is part of its parent's; branch that one."
        )
    # An edit is resent as text and images; its mentions would need the new chat's files, which aren't copied yet.
    if body.prompt is not None and body.prompt.mentions:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT, "An edited message can't carry @ mentions. Send them after it."
        )
    # Checked first, so a prompt without a key is refused before anything is saved.
    prompt = await prompt_message(body.prompt) if body.prompt is not None else None
    if prompt is not None:
        runnable_session(session, lookup)
    if await is_running(runs, store, session.id):
        raise HTTPException(status.HTTP_409_CONFLICT, BUSY)
    messages = await store.messages(session.id)
    lowest = 0 if prompt is not None else 1
    if not lowest <= body.keep <= len(messages):
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            f"Can't branch after {body.keep} messages: the chat has {len(messages)}.",
        )
    keep = branch_point(messages, body.keep)
    files = files_at(await session_snapshots(store.db, session.id), keep)
    branch = await store.branch(session, keep, files_tree=files.tree)
    if files.reason is not None:
        await store.append(branch, NoticeMessage(text=f"This branch starts with no files. {files.reason}"))
    if files.tree is None and prompt is None:
        return public(branch, running=False)
    # Kept aside: a refused queueing rolls the request's session back, and `branch` can't be read after that.
    branch_id = branch.id
    try:
        await queue_run(runs, branch, store, "branch", prompt=prompt)
    except HTTPException:
        # At the run cap (or any refusal): no half-made branch is left behind.
        await store.delete(branch_id)
        raise
    return public(branch, running=True)
