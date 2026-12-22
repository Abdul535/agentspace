"""HTTP route for outputs (ADR-056): the bytes of a file the model showed, to its owner only, never rendered."""

import re
from urllib.parse import quote

from fastapi import APIRouter, HTTPException, Response, status

from agentspace.api.deps import StoreDep, spends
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
}


def disposition(name: str) -> str:
    """`attachment` with an ASCII fallback name and the UTF-8 one (RFC 6266), so no name can break the header."""
    fallback = UNSAFE_FILENAME.sub("_", name) or "file"
    return f"attachment; filename=\"{fallback}\"; filename*=UTF-8''{quote(name, safe='')}"


@router.get("/{output_id}", response_class=Response, responses=FILE_RESPONSES)
@spends("sandbox")
async def download_output(output_id: str, store: StoreDep) -> Response:
    """The output's bytes with its sniffed type, sandboxed and sent as a download; 404 unless it's the caller's."""
    row = await owned_output(store.db, store.user_id, output_id)
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "This file no longer exists.")
    return Response(
        content=row.data,
        media_type=row.mime_type,
        headers={
            "Content-Disposition": disposition(row.name),
            "Content-Security-Policy": SANDBOX_CSP,
            "X-Content-Type-Options": "nosniff",
            # Not in the browser's HTTP cache: it is keyed by URL, not by who signed in, and a deleted output must
            # stop loading. The web app keeps its own in-memory copy per tab (ADR-056 §5).
            "Cache-Control": "no-store",
        },
    )
