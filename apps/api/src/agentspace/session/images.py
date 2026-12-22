"""Where the bytes of pasted images and tool screenshots live (ADR-077), apart from the messages that show them.

A saved message keeps each image's id (`ImageContent.id`); its bytes are read back only to show it to its owner
(`GET /images/{id}`), to put it into a model request or into an export. They are an object in the file store when
there is one, else in the image's row (ADR-086, `agentspace.blobs`); every caller goes through these functions, so
where the bytes live changes nothing outside this module. Messages saved before keep their images inline as base64
and are read as they are (ADR-015).
"""

import base64
import binascii
from collections.abc import AsyncIterator, Iterable, Iterator, Sequence
from dataclasses import dataclass

from sqlmodel import col, select
from sqlmodel.ext.asyncio.session import AsyncSession
from sqlmodel.sql.expression import SelectOfScalar

from agentspace.agent.messages import AgentMessage
from agentspace.ai.messages import ImageContent, TextContent, ToolResultMessage, UserMessage
from agentspace.blobs import keep_bytes, open_bytes, read_bytes, without_bytes
from agentspace.session.models import ImageRow

LOST_IMAGE = "[Image not shown: its saved copy is gone.]"
"""Stands in for an image whose bytes can't be found, so a model request never carries an empty one."""


@dataclass(frozen=True)
class StoredImage:
    """A stored image's bytes and type."""

    mime_type: str
    data: bytes


@dataclass(frozen=True)
class ImageInfo:
    """A stored image's type and size, read without its bytes."""

    mime_type: str
    size: int


@dataclass(frozen=True)
class OpenedImage:
    """A stored image on its way out: its type and size, and its bytes a piece at a time."""

    mime_type: str
    size: int
    pieces: AsyncIterator[bytes]


def image_blocks(messages: Iterable[AgentMessage]) -> Iterator[ImageContent]:
    """Every image block of the messages that can hold one (prompts and tool results), in order."""
    for message in messages:
        if isinstance(message, UserMessage | ToolResultMessage) and not isinstance(message.content, str):
            yield from (block for block in message.content if isinstance(block, ImageContent))


async def save_images(db: AsyncSession, *, user_id: str, session_id: str, message: AgentMessage) -> None:
    """Store the message's inline images and point their blocks at the copies, before the message is saved.

    Their rows are added to `db` only: written with the message, in the caller's transaction, or not at all, and an
    object uploaded for a row that never commits is deleted again (`blobs.keep_bytes`). The blocks keep their bytes
    in memory, so a run still sends them to the model without reading them back.
    """
    for block in image_blocks([message]):
        if block.id is not None or not block.data:
            continue  # stored already, as a resent image is
        try:
            data = base64.b64decode(block.data, validate=True)
        except binascii.Error:
            # Images are checked when they arrive (ADR-015), so this is a caller's bug: keep the bytes inline.
            continue
        row = ImageRow(user_id=user_id, session_id=session_id, mime_type=block.mime_type, size=len(data))
        # shortcut: uploaded inside the caller's transaction (a prompt's, under its user's row lock), one image at a
        # time; a prompt carries a few shrunk images (ADR-015), tens of ms in-region. Upload before it if that grows.
        await keep_bytes(db, row, data, "images")
        db.add(row)
        block.id = row.id


def owned(user_id: str, image_ids: Sequence[str]) -> SelectOfScalar[ImageRow]:
    """The query for the user's images among `image_ids`, without their bytes: `agentspace.blobs` reads those."""
    return (
        select(ImageRow)
        .options(without_bytes(ImageRow))
        .where(col(ImageRow.id).in_(list(set(image_ids))), ImageRow.user_id == user_id)
    )


async def image_info(db: AsyncSession, user_id: str, image_ids: Sequence[str]) -> dict[str, ImageInfo]:
    """The type and size of those of the user's stored images that exist, by id, in one query, without their bytes."""
    if not image_ids:
        return {}
    rows = await db.exec(
        select(ImageRow.id, ImageRow.mime_type, ImageRow.size).where(
            col(ImageRow.id).in_(list(set(image_ids))), ImageRow.user_id == user_id
        )
    )
    # TS: a dict comprehension, like Object.fromEntries(rows.map(...)).
    return {image_id: ImageInfo(mime_type, size) for image_id, mime_type, size in rows.all()}


async def open_image(db: AsyncSession, user_id: str, image_id: str) -> OpenedImage | None:
    """The user's stored image, to send a piece at a time; None, also when it is someone else's (ADR-025).

    Raises `blobs.BlobGoneError` when its bytes are missing from the file store, and `blobs.StorageError` when the
    store fails, before any byte is sent. Commits `db` once the image is found (`blobs.open_bytes`).
    """
    row = (await db.exec(owned(user_id, [image_id]))).first()
    if row is None:
        return None
    return OpenedImage(row.mime_type, row.size, await open_bytes(db, row))


async def read_images(db: AsyncSession, user_id: str, image_ids: Sequence[str]) -> dict[str, StoredImage]:
    """Those of the user's stored images that exist, by id, bytes and all; a failing file store raises
    `blobs.StorageError`."""
    if not image_ids:
        return {}
    rows = (await db.exec(owned(user_id, image_ids))).all()
    found = await read_bytes(db, rows)
    return {row.id: StoredImage(row.mime_type, found[row.id]) for row in rows if row.id in found}


async def load_image_bytes(db: AsyncSession, user_id: str, messages: Sequence[AgentMessage]) -> None:
    """Put the bytes back into the messages' stored images, in place, for a model request or an export.

    An image whose copy is gone becomes a short note, so a request never sends an empty image.
    """
    wanted = [block.id for block in image_blocks(messages) if block.id is not None and not block.data]
    if not wanted:
        return
    found = await read_images(db, user_id, wanted)
    for message in messages:
        if not isinstance(message, UserMessage | ToolResultMessage) or isinstance(message.content, str):
            continue
        for index, block in enumerate(message.content):
            if not isinstance(block, ImageContent) or block.id is None or block.data:
                continue
            if (image := found.get(block.id)) is None:  # TS: `:=` assigns and tests at once
                message.content[index] = TextContent(text=LOST_IMAGE)
            else:
                block.data = base64.b64encode(image.data).decode()
