"""HTTP route for session export (ADR-043): download a session as a Markdown or HTML file.

The file is sent as it is written, a batch of messages at a time (ADR-086), so a long chat is never whole in this
server's memory, and it is a counted transfer.
"""

from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Annotated

from asyncer import asyncify
from fastapi import APIRouter, Depends, Query, Response

from agentspace.api.deps import RunsDep, SessionRowDep, StoreDep, spends
from agentspace.api.transfers import BUSY_RESPONSE, ClosingStreamingResponse, transfer_slot
from agentspace.outputs.store import owned_bytes
from agentspace.session.db import release
from agentspace.session.export import EXPORT_BATCH, Export, ExportFormat, Stored, cost_text
from agentspace.session.images import image_blocks, image_info, read_images
from agentspace.session.store import SessionStore

router = APIRouter(prefix="/sessions", tags=["sessions"])

# The two media types the route can answer with, for the OpenAPI spec (the body is a file, not JSON).
FILE_RESPONSES: dict[int | str, dict] = {
    200: {
        "description": "The session as a file, sent as an attachment while it is written.",
        "content": {"text/markdown": {"schema": {"type": "string"}}, "text/html": {"schema": {"type": "string"}}},
    },
    **BUSY_RESPONSE,
}


# A counted transfer (ADR-086): the slot is held until the last piece is sent.
@router.get(
    "/{session_id}/export", response_class=Response, responses=FILE_RESPONSES, dependencies=[Depends(transfer_slot)]
)
@spends("sandbox")
async def export_session_file(
    session: SessionRowDep,
    store: StoreDep,
    runs: RunsDep,
    # TS: `Query()` says it comes from `?format=`; the Literal type makes anything else a 422.
    format: Annotated[ExportFormat, Query()] = "markdown",
) -> Response:
    """The session's saved transcript as a file, sent as it is written; mid-run it says so and leaves out the reply in
    progress."""
    running = await runs.active(store.db, session.id) is not None
    # The messages saved by now: one saved while the file is sent is left for the next export.
    end = await store.length(session.id)
    totals = await store.reply_totals(session.id, through=end)
    # The connection goes back while the file is sent; each batch takes it again for its reads.
    await release(store.db)
    export = Export(
        session,
        format,
        cost=cost_text(totals.replies, totals.total, estimated=totals.estimated),
        running=running,
        now=datetime.now(UTC),
        total=end,
    )
    return ClosingStreamingResponse(
        written(store, session.id, export, end),
        media_type=export.media_type,
        headers={"Content-Disposition": f'attachment; filename="{export.filename}"'},
    )


async def written(store: SessionStore, session_id: str, export: Export, end: int) -> AsyncIterator[bytes]:
    """The file a piece at a time: its head, then each batch of messages as it is read, then its end.

    A batch reads its messages, its stored pictures' sizes and the bytes of the images it embeds (only those the
    image budget lets in), then gives the connection back before it is written and sent (ADR-074). A failure midway
    cuts the download, which the browser sees as unfinished.
    """
    db = store.db
    yield export.head().encode()
    for start in range(0, end, EXPORT_BATCH):
        if export.cut:
            break
        messages = await store.messages(session_id, start=start, end=min(start + EXPORT_BATCH, end))
        stored_ids = [block.id for block in image_blocks(messages) if block.id is not None and not block.data]
        sizes = {image_id: info.size for image_id, info in (await image_info(db, store.user_id, stored_ids)).items()}
        wanted = export.wanted(messages, sizes)
        images = await read_images(db, store.user_id, wanted.images)
        outputs = await owned_bytes(db, store.user_id, wanted.outputs)
        await release(db)
        stored = Stored(sizes, {image_id: image.data for image_id, image in images.items()}, outputs)
        # Writing a batch is CPU work, so it runs on a worker thread, off the event loop.
        for piece in await asyncify(export.batch)(messages, stored):
            yield piece.encode()
    yield export.tail().encode()
