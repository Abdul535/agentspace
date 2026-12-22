"""HTTP route for session export (ADR-043): download a session as a Markdown or HTML file."""

from datetime import UTC, datetime
from typing import Annotated

from asyncer import asyncify
from fastapi import APIRouter, Query, Response

from agentspace.api.deps import RunsDep, SessionRowDep, StoreDep, spends
from agentspace.outputs.store import owned_bytes
from agentspace.session.db import release
from agentspace.session.export import ExportFormat, export_session, shown_images
from agentspace.session.images import load_image_bytes

router = APIRouter(prefix="/sessions", tags=["sessions"])

# The two media types the route can answer with, for the OpenAPI spec (the body is a file, not JSON).
FILE_RESPONSES: dict[int | str, dict] = {
    200: {
        "description": "The session as a file, sent as an attachment.",
        "content": {"text/markdown": {"schema": {"type": "string"}}, "text/html": {"schema": {"type": "string"}}},
    }
}


@router.get("/{session_id}/export", response_class=Response, responses=FILE_RESPONSES)
@spends("sandbox")
async def export_session_file(
    session: SessionRowDep,
    store: StoreDep,
    runs: RunsDep,
    # TS: `Query()` says it comes from `?format=`; the Literal type makes anything else a 422.
    format: Annotated[ExportFormat, Query()] = "markdown",
) -> Response:
    """The session's saved transcript as a file; mid-run it says so and leaves out the reply in progress."""
    messages = await store.messages(session.id)
    # Stored images are ids in their messages (ADR-077): the file shows them, so their bytes are read back in.
    await load_image_bytes(store.db, store.user_id, messages)
    # The bytes of the images the model showed (ADR-056), for the HTML page to embed.
    outputs = await owned_bytes(store.db, store.user_id, shown_images(messages)) if format == "html" else {}
    running = await runs.active(store.db, session.id) is not None
    # Everything is read: the connection goes back before the rendering, which can take a while (ADR-074).
    await release(store.db)
    # Rendering a long transcript is CPU work, so it runs on a worker thread, off the event loop.
    file = await asyncify(export_session)(
        session, messages, format, running=running, now=datetime.now(UTC), outputs=outputs
    )
    return Response(
        content=file.body,
        media_type=file.media_type,
        headers={"Content-Disposition": f'attachment; filename="{file.filename}"'},
    )
