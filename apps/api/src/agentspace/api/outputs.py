"""HTTP route for outputs (ADR-056): the bytes of a file the model showed, to its owner only, never rendered."""

import re
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, Response, status

from agentspace.api.deps import StoreDep, spends
from agentspace.api.transfers import BUSY_RESPONSE, ClosingStreamingResponse, transfer_slot
from agentspace.blobs import BlobGoneError, StorageError, open_bytes
from agentspace.outputs.store import owned_output

router = APIRouter(prefix="/outputs", tags=["outputs"])

# Even a browser that renders the file (a plain link in local mode) runs no script and loads nothing in our origin.
SANDBOX_CSP = "sandbox; default-src 'none'; img-src data:; style-src 'unsafe-inline'"
# Anything but these in the ASCII `filename=` becomes `_`; the real name goes in `filename*`.
UNSAFE_FILENAME = re.compile(r"[^A-Za-z0-9._ ()+-]")

FILE_RESPONSES: dict[int | str, dict] = {
    200: {
        "description": "The file's bytes, as an attachment, typed from its content.",
        "content": {"application/octet-stream": {"schema": {"type": "string", "format": "binary"}}},
    },
    404: {"description": "No such output, or it is someone else's."},
    502: {"description": "The file store failed; try again."},
    **BUSY_RESPONSE,
}


def disposition(name: str) -> str:
    """`attachment` with an ASCII fallback name and the UTF-8 one (RFC 6266), so no name can break the header."""
    fallback = UNSAFE_FILENAME.sub("_", name) or "file"
    return f"attachment; filename=\"{fallback}\"; filename*=UTF-8''{quote(name, safe='')}"


# A counted transfer (ADR-086): the slot is held until the last piece is sent.
@router.get("/{output_id}", response_class=Response, responses=FILE_RESPONSES, dependencies=[Depends(transfer_slot)])
@spends("sandbox")
async def download_output(output_id: str, store: StoreDep) -> Response:
    """The output's bytes with its sniffed type, sandboxed and sent as a download a piece at a time, from the file
    store or its row; 404 unless it's the caller's."""
    row = await owned_output(store.db, store.user_id, output_id)
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "This file no longer exists.")
    try:
        # Gives the request's connection back first: none is held while the file store answers or the bytes go out.
        pieces = await open_bytes(store.db, row)
    except BlobGoneError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "This file no longer exists.") from exc
    except StorageError as exc:
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, str(exc)) from exc
    return ClosingStreamingResponse(
        pieces,
        media_type=row.mime_type,
        headers={
            # Known before the first byte, so the browser shows progress and a cut-off body reads as cut.
            "Content-Length": str(row.size),
            "Content-Disposition": disposition(row.name),
            "Content-Security-Policy": SANDBOX_CSP,
            "X-Content-Type-Options": "nosniff",
            # Not in the browser's HTTP cache: it is keyed by URL, not by who signed in, and a deleted output must
            # stop loading. The web app keeps its own in-memory copy per tab (ADR-056 §5).
            "Cache-Control": "no-store",
        },
    )
