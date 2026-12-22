"""Where the bytes of shown files (ADR-056) and stored pictures (ADR-077) live: a bucket, or their rows (ADR-086).

With `AGENTSPACE_STORAGE_BUCKET` set, each one's bytes are an object in that S3-compatible bucket (AWS S3 in
production; MinIO or Supabase Storage's S3 endpoint work too) and its row keeps only the object's key. Without one
(local mode, the tests by default) the row keeps the bytes, as before. Both shapes are read, so rows saved before a
bucket was set, or while it couldn't be reached, keep working.

The bucket rides on the DB session factory (`session_factory(engine, bucket=...)`): every caller that has a DB session
reaches it without passing it along, so where bytes live is this module's business alone. Bytes are read as a stream
of small pieces from either place, so a big file never sits whole in memory.
"""

import asyncio
import logging
from collections.abc import AsyncGenerator, AsyncIterator, Sequence
from datetime import timedelta
from functools import partial
from typing import TYPE_CHECKING, Any, Literal, cast

import obstore
from obstore.exceptions import BaseError as ObstoreError
from obstore.store import S3Store
from sqlalchemy import event, func
from sqlalchemy.orm import QueryableAttribute, Session, SessionTransaction, defer
from sqlalchemy.orm.interfaces import LoaderOption
from sqlmodel import col, select
from sqlmodel.ext.asyncio.session import AsyncSession

from agentspace.metrics import MetricSink, cloudwatch, file_store_failure_record
from agentspace.outputs.models import OutputFileRow
from agentspace.session.db import BUCKET_INFO, release
from agentspace.session.models import ImageRow

# Types only: obstore's config types don't exist at runtime, and settings would import this module back.
if TYPE_CHECKING:
    from obstore.store import S3Config

    from agentspace.config import Settings

log = logging.getLogger(__name__)

MIB = 1024 * 1024
CHUNK_BYTES = 256 * 1024
"""A piece of a streamed file: a hundred downloads at once hold a few dozen MB, not a hundred files."""
SLICE_BYTES = 4 * MIB
"""The most of a row's bytes one query reads, for bytes kept in Postgres; the connection goes back between slices."""
PUT_SECONDS = 30.0
"""An upload's limit, retries included; a 25 MB file takes about a second within one AWS region."""
STALL_SECONDS = 30.0
"""How long a read may wait for the bucket's next piece (or its first answer) before it counts as failed."""
DELETE_SECONDS = 60.0
"""A deletion's limit, listing included."""
TRANSFER_SECONDS = 30 * 60
"""The client's limit on one whole request: a download paced by a slow browser may take minutes; stalls are caught
by `STALL_SECONDS` instead."""
STORE_FAILED = "The file store didn't answer. Try again in a moment."
"""What a person is told when the bucket fails a read; the cause goes to the log."""
PENDING_INFO = "agentspace.new_objects"
"""A DB session's `info` key for the objects uploaded in its transaction whose rows aren't committed yet."""

# Each kind of row whose bytes may live in the bucket, and the folder its objects go in.
type StoredRow = OutputFileRow | ImageRow
type Kind = Literal["outputs", "images"]

# Deletions of objects whose rows were never saved, still running; kept so they aren't garbage-collected mid-call.
_deleting: set[asyncio.Task[None]] = set()


class StorageError(Exception):
    """The bucket failed (unreachable, refused, timed out); the message is safe to show."""


class BlobGoneError(StorageError):
    """A row's object isn't in the bucket: deleted by hand, or lost."""


class Bucket:
    """An S3-compatible bucket, through obstore: Rust's `object_store` with async calls, streamed reads and AWS's own
    credential chain (environment, ECS task role), already in the image as a dependency of Daytona's SDK.

    Every failed call is counted (`FileStoreFailures`) for the alarm on a failing bucket."""

    def __init__(self, store: S3Store, *, metrics: MetricSink | None = None, namespace: str = "agentspace") -> None:
        """Wraps a configured store; `from_settings` makes one. `metrics` gets a record for each failed call."""
        self._store = store
        self._metrics = metrics
        self._namespace = namespace

    @classmethod
    def from_settings(cls, settings: "Settings") -> "Bucket | None":
        """The bucket `settings` name, or None when none is set (bytes stay in their rows)."""
        if not settings.storage_bucket:
            return None
        config: S3Config = {}
        if settings.storage_region:
            config["region"] = settings.storage_region
        if settings.storage_endpoint:
            # MinIO, Supabase Storage and test doubles take path-style URLs (`<endpoint>/<bucket>/<key>`).
            config["endpoint"] = settings.storage_endpoint
        else:
            # AWS's own style, `<bucket>.s3.<region>.amazonaws.com`, which every bucket supports.
            config["virtual_hosted_style_request"] = True
        store = S3Store(
            settings.storage_bucket,
            config=config,
            client_options={
                "allow_http": settings.storage_endpoint.startswith("http://"),
                "connect_timeout": timedelta(seconds=5),
                "timeout": timedelta(seconds=TRANSFER_SECONDS),
            },
            retry_config={
                "max_retries": 3,
                "retry_timeout": timedelta(seconds=PUT_SECONDS / 2),
                "backoff": {
                    "init_backoff": timedelta(milliseconds=100),
                    "max_backoff": timedelta(seconds=2),
                    "base": 2,
                },
            },
        )
        metrics = cloudwatch if settings.worker_metrics == "cloudwatch" else None
        return cls(store, metrics=metrics, namespace=settings.worker_metrics_namespace)

    async def put(self, key: str, data: bytes) -> None:
        """Write `data` as the object `key`, replacing any."""
        try:
            async with asyncio.timeout(PUT_SECONDS):
                await obstore.put_async(self._store, key, data)
        except (ObstoreError, OSError, TimeoutError) as exc:
            self._count_failure("put")
            raise StorageError(f"The file store didn't take the file ({type(exc).__name__}).") from exc

    async def read(self, key: str) -> bytes:
        """The whole object, for bytes that are used whole (a picture in a model request)."""
        try:
            async with asyncio.timeout(STALL_SECONDS):
                result = await obstore.get_async(self._store, key)
                return bytes(await result.bytes_async())
        except FileNotFoundError as exc:
            raise BlobGoneError("The file is missing from the file store.") from exc
        except (ObstoreError, OSError, TimeoutError) as exc:
            log.warning("The file store failed to send %s: %r", key, exc)
            self._count_failure("get")
            raise StorageError(STORE_FAILED) from exc

    async def open(self, key: str) -> AsyncIterator[bytes]:
        """The object as a stream of pieces; asks for it first, so a missing one raises here, before any is sent."""
        try:
            async with asyncio.timeout(STALL_SECONDS):
                result = await obstore.get_async(self._store, key)
        except FileNotFoundError as exc:
            raise BlobGoneError("The file is missing from the file store.") from exc
        except (ObstoreError, OSError, TimeoutError) as exc:
            log.warning("The file store failed to send %s: %r", key, exc)
            self._count_failure("get")
            raise StorageError(STORE_FAILED) from exc
        return self._pieces(result.stream(min_chunk_size=CHUNK_BYTES))

    async def _pieces(self, stream: AsyncIterator[bytes]) -> AsyncGenerator[bytes]:
        """The bucket's stream, each wait for a piece bounded, every failure a `StorageError`."""
        while True:
            try:
                # Around the wait for the next piece only, never across `yield`: the browser's pace is not a stall.
                async with asyncio.timeout(STALL_SECONDS):
                    piece = await anext(stream)
            except StopAsyncIteration:
                return
            except (ObstoreError, OSError, TimeoutError) as exc:
                self._count_failure("stream")
                raise StorageError(f"The file store stopped sending the file ({type(exc).__name__}).") from exc
            yield piece

    async def delete(self, keys: Sequence[str]) -> None:
        """Delete the objects (missing ones are no error), a thousand to a request."""
        if not keys:
            return
        try:
            async with asyncio.timeout(DELETE_SECONDS):
                await obstore.delete_async(self._store, list(keys))
        except (ObstoreError, OSError, TimeoutError) as exc:
            self._count_failure("delete")
            raise StorageError(f"The file store didn't delete the files ({type(exc).__name__}).") from exc

    async def delete_under(self, prefix: str) -> None:
        """Delete every object whose key starts with `prefix`, such as a chat's folder."""
        try:
            async with asyncio.timeout(DELETE_SECONDS):
                listing = obstore.list(self._store, prefix, chunk_size=1000)
                # TS: a nested comprehension, like (await Array.fromAsync(listing)).flat().map((meta) => meta.path).
                keys = [meta["path"] async for batch in listing for meta in batch]
        except (ObstoreError, OSError, TimeoutError) as exc:
            self._count_failure("list")
            raise StorageError(f"The file store didn't list the files ({type(exc).__name__}).") from exc
        await self.delete(keys)

    def _count_failure(self, operation: str) -> None:
        """Count one failed call; the caller logs it where it handles the error."""
        if self._metrics is not None:
            self._metrics(file_store_failure_record(operation, self._namespace))


def bucket_of(db: AsyncSession) -> Bucket | None:
    """The bucket the DB session's factory was given, or None when bytes stay in rows."""
    return db.info.get(BUCKET_INFO)


def chat_prefix(user_id: str, session_id: str) -> str:
    """The folder of one chat's objects: deleting the chat deletes it whole."""
    return f"{user_id}/{session_id}/"


def object_key(kind: Kind, row: StoredRow) -> str:
    """Where a row's bytes go in the bucket: in its chat's folder, by kind and id."""
    return f"{chat_prefix(row.user_id, row.session_id)}{kind}/{row.id}"


def without_bytes(model: type[StoredRow]) -> LoaderOption:
    """The query option that loads `model`'s rows without their bytes, which `open_bytes` and `read_bytes` fetch:
    reading `data` off such a row raises instead of quietly loading a whole file."""
    # TS: `cast` is like `as`, for the type checker only: SQLModel types a column as its value, `defer` wants a column.
    return defer(cast(QueryableAttribute[Any], model.data), raiseload=True)


async def keep_bytes(db: AsyncSession, row: StoredRow, data: bytes, kind: Kind) -> None:
    """Put `data` where `row`'s bytes go, before the row is added to `db`: an object in the bucket whose key the row
    keeps, or the row itself without a bucket.

    An upload that fails keeps the bytes in the row instead: saving matters more than where, and both shapes read the
    same. An object whose row never commits (a refused save, a prompt rolled back) is deleted again in the background.
    """
    bucket = bucket_of(db)
    if bucket is None:
        row.data = data
        return
    key = object_key(kind, row)
    try:
        await bucket.put(key, data)
    except StorageError as exc:
        log.warning("Kept %s %s in Postgres, as the file store failed: %s", kind, row.id, exc.__cause__ or exc)
        row.data = data
        return
    row.object_key = key
    _delete_unless_committed(db, bucket, key)


def _delete_unless_committed(db: AsyncSession, bucket: Bucket, key: str) -> None:
    """Delete the new object `key` again if `db`'s transaction ends (rolled back, or closed) without committing."""
    sync = db.sync_session
    pending: list[str] | None = sync.info.get(PENDING_INFO)
    if pending is None:
        pending = sync.info[PENDING_INFO] = []
        # Once per DB session: a commit makes the objects its rows point at safe; any other end orphans them.
        event.listen(sync, "after_commit", lambda _session: pending.clear())
        event.listen(sync, "after_transaction_end", partial(_transaction_ended, bucket, pending))
    pending.append(key)


def _transaction_ended(bucket: Bucket, pending: list[str], _session: Session, transaction: SessionTransaction) -> None:
    """Delete the objects still pending when the session's outer transaction ends: their rows were never committed."""
    if transaction.parent is not None or not pending:
        return  # a savepoint, or nothing uploaded since the last commit
    keys = list(pending)
    pending.clear()
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        log.warning("Left %d objects in the file store whose rows were never saved: %s", len(keys), keys)
        return
    task = loop.create_task(_delete_orphans(bucket, keys), name="agentspace:delete-orphans")
    _deleting.add(task)
    task.add_done_callback(_deleting.discard)


async def _delete_orphans(bucket: Bucket, keys: list[str]) -> None:
    """Delete objects whose rows were never saved; a failure only warns, leaving them for a sweep."""
    try:
        await bucket.delete(keys)
    except StorageError as exc:
        log.warning("Couldn't delete %d objects whose rows were never saved (%s): %s", len(keys), exc, keys)


async def open_bytes(db: AsyncSession, row: StoredRow) -> AsyncIterator[bytes]:
    """`row`'s bytes as a stream of pieces, from the bucket or a slice of the row at a time.

    Raises `BlobGoneError` when its object is missing, and `StorageError` when the bucket fails or this server has none
    to read it from, both before any of it is sent. The row needn't have its `data` loaded.

    Commits `db` first (`release`): no connection is held while the bucket answers or the pieces are sent.
    """
    # ADR-074: a slow bucket or browser must not tie up the pool; bytes kept in the row take it a slice at a time.
    await release(db)
    if row.object_key is None:
        return _row_pieces(db, type(row), row.id, row.size)
    bucket = bucket_of(db)
    if bucket is None:
        raise StorageError("This file is in a file store this server isn't set up to reach.")
    try:
        return await bucket.open(row.object_key)
    except BlobGoneError:
        log.warning("The object of %s %s is missing from the file store.", type(row).__name__, row.id)
        raise


async def _row_pieces(db: AsyncSession, model: type[StoredRow], row_id: str, size: int) -> AsyncGenerator[bytes]:
    """Bytes kept in a row, a slice per query, the connection given back between slices (ADR-074)."""
    for start in range(0, size, SLICE_BYTES):
        # TS: Postgres counts a substring's start from 1, unlike slice().
        query = select(func.substring(col(model.data), start + 1, SLICE_BYTES)).where(col(model.id) == row_id)
        piece = (await db.exec(query)).first()
        await release(db)
        if not piece:
            raise BlobGoneError("The file was deleted while it was being sent.")
        for offset in range(0, len(piece), CHUNK_BYTES):
            yield piece[offset : offset + CHUNK_BYTES]


async def read_bytes(db: AsyncSession, rows: Sequence[StoredRow]) -> dict[str, bytes]:
    """The whole bytes of each row that still has them, by row id: those in rows in one query, the bucket's a few at
    a time. Objects missing from the bucket are left out, like deleted rows; a failing bucket raises `StorageError`.

    Commits `db` before reading the bucket (`release`), so call it outside a transaction the caller still needs."""
    found: dict[str, bytes] = {}
    by_model: dict[type[StoredRow], list[str]] = {}
    for row in rows:
        if row.object_key is None:
            by_model.setdefault(type(row), []).append(row.id)
    for model, ids in by_model.items():
        query = select(col(model.id), col(model.data)).where(col(model.id).in_(ids))
        found.update({row_id: data for row_id, data in (await db.exec(query)).all() if data is not None})
    keyed = [row for row in rows if row.object_key is not None]
    if not keyed:
        return found
    bucket = bucket_of(db)
    if bucket is None:
        raise StorageError("These files are in a file store this server isn't set up to reach.")
    # No connection is held while the bucket answers (ADR-074): a slow one must not tie up the pool.
    await release(db)
    # A few at a time: a long chat's pictures for one model request shouldn't open a connection each at once.
    gate = asyncio.Semaphore(8)

    async def fetch(row: StoredRow) -> None:
        """One object's bytes into `found`; a missing one is left out."""
        assert row.object_key is not None  # filtered above; tells the type checker
        async with gate:
            try:
                found[row.id] = await bucket.read(row.object_key)
            except BlobGoneError:
                log.warning("The object of %s %s is missing from the file store.", type(row).__name__, row.id)

    # TS: like Promise.all, but the first failure cancels the rest instead of leaving them running.
    async with asyncio.TaskGroup() as group:
        for row in keyed:
            group.create_task(fetch(row))
    return found


async def forget_chat(db: AsyncSession, user_id: str, session_id: str) -> None:
    """Delete a deleted chat's objects (its rows went with it); a failure only warns, leaving them for a sweep."""
    bucket = bucket_of(db)
    if bucket is None:
        return
    try:
        await bucket.delete_under(chat_prefix(user_id, session_id))
    except StorageError as exc:
        log.warning("Couldn't delete the files of deleted chat %s: %s", session_id, exc)
