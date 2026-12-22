"""HTTP route for stored images (ADR-077): the bytes of an image pasted into a prompt or returned by a tool, to its
owner only."""

from fastapi import APIRouter, HTTPException, Response, status

from agentspace.api.deps import StoreDep
from agentspace.api.transfers import ClosingStreamingResponse
from agentspace.blobs import BlobGoneError, StorageError
from agentspace.session.images import open_image

router = APIRouter(prefix="/images", tags=["images"])

# Only the four types images are saved as (ADR-015); anything else is served as plain bytes, never rendered.
SHOWN_TYPES = frozenset({"image/png", "image/jpeg", "image/gif", "image/webp"})
# Even a browser that opens the URL on its own runs no script and loads nothing in our origin.
SANDBOX_CSP = "sandbox; default-src 'none'"

IMAGE_RESPONSES: dict[int | str, dict] = {
    200: {
        "description": "The image's bytes, typed as it was saved.",
        "content": {mime: {"schema": {"type": "string", "format": "binary"}} for mime in sorted(SHOWN_TYPES)},
    },
    404: {"description": "No such image, or it is someone else's."},
    502: {"description": "The file store failed; try again."},
}


@router.get("/{image_id}", response_class=Response, responses=IMAGE_RESPONSES)
async def get_image(image_id: str, store: StoreDep) -> Response:
    """The stored image's bytes; 404 unless it's the caller's.

    A stored image never changes, so the browser may keep it for a year without asking again. `private` keeps shared
    caches out, and `Vary: Authorization` keeps one signed-in user's copy from being served to another.

    Sent a piece at a time, from the file store or its row (ADR-086). Not a counted transfer: a chat page asks for
    each of its pictures, which are shrunk when saved (ADR-015), and they must show while big downloads wait.
    """
    try:
        # Gives the request's connection back first: none is held while the file store answers or the bytes go out.
        image = await open_image(store.db, store.user_id, image_id)
    except BlobGoneError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "This image no longer exists.") from exc
    except StorageError as exc:
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, str(exc)) from exc
    if image is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "This image no longer exists.")
    return ClosingStreamingResponse(
        image.pieces,
        media_type=image.mime_type if image.mime_type in SHOWN_TYPES else "application/octet-stream",
        headers={
            "Content-Length": str(image.size),
            "Cache-Control": "private, max-age=31536000, immutable",
            "Vary": "Authorization",
            "Content-Security-Policy": SANDBOX_CSP,
            "X-Content-Type-Options": "nosniff",
        },
    )
