"""HTTP route for session export (ADR-043): download a session as a Markdown or HTML file."""

from datetime import UTC, datetime
from typing import Annotated

from asyncer import asyncify
from fastapi import APIRouter, Query, Response

from agentspace.api.deps import RunsDep, SessionRowDep, StoreDep
from agentspace.session.export import ExportFormat, export_session

router = APIRouter(prefix="/sessions", tags=["sessions"])

# The two media types the route can answer with, for the OpenAPI spec (the body is a file, not JSON).
FILE_RESPONSES: dict[int | str, dict] = {
    200: {
        "description": "The session as a file, sent as an attachment.",
        "content": {"text/markdown": {"schema": {"type": "string"}}, "text/html": {"schema": {"type": "string"}}},
    }
}


@router.get("/{session_id}/export", response_class=Response, responses=FILE_RESPONSES)
async def export_session_file(
    session: SessionRowDep,
    store: StoreDep,
    runs: RunsDep,
    # TS: `Query()` says it comes from `?format=`; the Literal type makes anything else a 422.
    format: Annotated[ExportFormat, Query()] = "markdown",
) -> Response:
    """The session's saved transcript as a file; mid-run it says so and leaves out the reply in progress."""
    messages = await store.messages(session.id)
    running = await runs.active(store.db, session.id) is not None
    # Rendering a long transcript is CPU work, so it runs on a worker thread, off the event loop.
    file = await asyncify(export_session)(session, messages, format, running=running, now=datetime.now(UTC))
    return Response(
        content=file.body,
        media_type=file.media_type,
        headers={"Content-Disposition": f'attachment; filename="{file.filename}"'},
    )
