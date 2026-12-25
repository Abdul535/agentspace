"""Shown files and stored pictures in a file store (ADR-086): their bytes in an S3 bucket, only metadata in Postgres.

The bucket is moto's S3 server, run in this process: offline, as in CI, and spoken to over real S3 HTTP by the same
client production uses. Without a bucket (the last test here, and every other test file) the bytes stay in their rows.
"""

import asyncio
import base64
import json
import time
import uuid
from collections.abc import AsyncIterator, Iterator
from pathlib import Path
from typing import Any, cast

import pg
import pytest
from connection_watch import ConnectionWatch
from fakes import use_fakes
from fastapi import FastAPI
from fastapi.testclient import TestClient
from moto.server import ThreadedMotoServer
from pg import db_rows
from sqlalchemy.ext.asyncio import async_sessionmaker
from sqlmodel.ext.asyncio.session import AsyncSession
from test_auth import SUPABASE_URL, FixedKeys, auth, make_token
from test_outputs import png
from transcript import transcript

from agentspace.ai.messages import FileContent, ImageContent, TextContent, ToolCall, UserMessage
from agentspace.ai.providers.fake import FakeProvider, text_reply, tool_reply
from agentspace.auth import TokenVerifier
from agentspace.blobs import Bucket
from agentspace.config import Settings
from agentspace.main import create_app
from agentspace.outputs.store import OutputLimitError, OutputStore
from agentspace.session.db import BUCKET_INFO, create_engine, release, session_factory
from agentspace.session.images import LOST_IMAGE
from agentspace.session.models import SessionRow
from agentspace.session.store import SessionStore

ALICE = auth(make_token(sub="alice"))
BOB = auth(make_token(sub="bob"))
REGION = "us-east-1"


@pytest.fixture(scope="session")
def s3_server() -> Iterator[str]:
    """An S3 stand-in for the whole run, moto's server on a free port of this machine; its URL."""
    server = ThreadedMotoServer(ip_address="127.0.0.1", port=0, verbose=False)
    server.start()
    host, port = server.get_host_and_port()
    yield f"http://{host}:{port}"
    server.stop()


@pytest.fixture
def s3(s3_server: str, monkeypatch: pytest.MonkeyPatch) -> Any:
    """A boto3 client of the stand-in, to look into buckets; the app's own client reads the same `AWS_*` keys."""
    # Without keys in the environment, the AWS client would ask the machine's instance metadata for some.
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "test")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "test")
    monkeypatch.delenv("AWS_SESSION_TOKEN", raising=False)
    # Imported here: boto3 is a test-only dependency, and slow to import.
    import boto3

    return boto3.client(
        "s3", endpoint_url=s3_server, region_name=REGION, aws_access_key_id="test", aws_secret_access_key="test"
    )


@pytest.fixture
def bucket(s3: Any) -> str:
    """A new empty bucket of this test's own; its name."""
    name = f"test-{uuid.uuid4().hex[:16]}"
    s3.create_bucket(Bucket=name)
    return name


def bucket_settings(tmp_path: Path, bucket: str, endpoint: str, *, metrics: bool = False) -> Settings:
    """Settings of an app with sign-in on whose shown files and pictures go to `bucket` at `endpoint`; with `metrics`,
    it prints CloudWatch's metric lines as production does."""
    return Settings(
        _env_file=None,
        data_dir=tmp_path,
        supabase_url=SUPABASE_URL,
        storage_bucket=bucket,
        storage_endpoint=endpoint,
        storage_region=REGION,
        worker_metrics="cloudwatch" if metrics else "off",
    )


def failures_counted(printed: str) -> list[str]:
    """The operations of the file store's failed calls among the metric lines printed, in order."""
    records = [json.loads(line) for line in printed.splitlines() if line.startswith('{"_aws"')]
    return [record["Operation"] for record in records if "FileStoreFailures" in record]


@pytest.fixture
def settings(tmp_path: Path, s3_server: str, bucket: str) -> Settings:
    """Settings of an app whose shown files and pictures go to this test's bucket."""
    return bucket_settings(tmp_path, bucket, s3_server)


@pytest.fixture
def fake() -> FakeProvider:
    return FakeProvider([])


def signed_in(settings: Settings, fake: FakeProvider) -> TestClient:
    """A client of an app made with `settings` that checks the test tokens, its runs answered by `fake`."""
    app = create_app(settings)
    app.state.auth = TokenVerifier(SUPABASE_URL, keys=FixedKeys())
    use_fakes(app, provider=fake)
    return TestClient(app)


@pytest.fixture
def client(settings: Settings, fake: FakeProvider) -> Iterator[TestClient]:
    """The app with sign-in on and a bucket."""
    with signed_in(settings, fake) as client:
        yield client


@pytest.fixture
async def db_factory(database_url: str, settings: Settings) -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    """DB sessions that reach the test's bucket, with one chat `s1` of the local user saved."""
    engine = create_engine(database_url)
    factory = session_factory(engine, bucket=Bucket.from_settings(settings))
    async with factory() as db:
        db.add(SessionRow(id="s1", user_id="local", provider="fake", model="fake", system_prompt="", tools=[]))
        await db.commit()
    yield factory
    await engine.dispose()


def objects(s3: Any, bucket: str) -> dict[str, bytes]:
    """Every object in the bucket, by key."""
    listed = s3.list_objects_v2(Bucket=bucket).get("Contents", [])
    return {item["Key"]: s3.get_object(Bucket=bucket, Key=item["Key"])["Body"].read() for item in listed}


def keys_in(s3: Any, bucket: str) -> set[str]:
    """The bucket's keys; unlike `objects`, it reads none, so a delete in the background can't race it (NoSuchKey)."""
    return {item["Key"] for item in s3.list_objects_v2(Bucket=bucket).get("Contents", [])}


async def until_keys(s3: Any, bucket: str, keys: set[str]) -> None:
    """Wait (5 s at most) until the bucket holds exactly `keys`: objects whose rows never saved go in the background."""
    deadline = time.monotonic() + 5
    while (found := keys_in(s3, bucket)) != keys:
        assert time.monotonic() < deadline, f"the bucket holds {found}, not {keys}"
        await asyncio.sleep(0.05)


def show(client: TestClient, fake: FakeProvider, tmp_path: Path, name: str, data: bytes) -> dict[str, Any]:
    """Alice's new chat shows the workspace file `name` holding `data`; the file block, with the chat's id."""
    session_id = client.post("/sessions", json={}, headers=ALICE).json()["id"]
    folder = tmp_path / "workspaces" / session_id
    folder.mkdir(parents=True)
    (folder / name).write_bytes(data)
    fake.replies = [tool_reply(ToolCall(id="c1", name="show_file", arguments={"path": name})), text_reply("There.")]
    assert client.post(f"/sessions/{session_id}/messages", json={"content": "Show me"}, headers=ALICE).is_success
    result = next(m for m in transcript(client, session_id, headers=ALICE) if m["role"] == "tool_result")
    block = next(b for b in result["content"] if b["type"] == "file")
    return block | {"session_id": session_id}


def html_export(client: TestClient, session_id: str) -> str:
    """Alice's chat exported as HTML."""
    response = client.get(f"/sessions/{session_id}/export", params={"format": "html"}, headers=ALICE)
    assert response.status_code == 200
    return response.text


def test_a_shown_file_goes_to_the_bucket_and_only_its_owner_downloads_it(
    client: TestClient, fake: FakeProvider, tmp_path: Path, s3: Any, bucket: str
) -> None:
    picture = png()
    block = show(client, fake, tmp_path, "chart.png", picture)

    key = f"alice/{block['session_id']}/outputs/{block['id']}"
    assert objects(s3, bucket) == {key: picture}
    # Postgres keeps what the file is and where its bytes are, never the bytes.
    assert db_rows("SELECT data IS NULL, object_key, size FROM output_files") == [(True, key, len(picture))]
    mine = client.get(f"/outputs/{block['id']}", headers=ALICE)
    assert mine.status_code == 200 and mine.content == picture
    assert mine.headers["content-length"] == str(len(picture))
    assert mine.headers["content-disposition"].startswith("attachment;")
    assert client.get(f"/outputs/{block['id']}", headers=BOB).status_code == 404
    # The export reads it from the bucket too, to embed it.
    assert base64.b64encode(picture).decode() in html_export(client, block["session_id"])


def test_a_pasted_picture_goes_to_the_bucket_and_still_reaches_the_model(
    client: TestClient, fake: FakeProvider, s3: Any, bucket: str
) -> None:
    fake.replies = [text_reply("A red square."), text_reply("Still red.")]
    picture = png()
    session_id = client.post("/sessions", json={}, headers=ALICE).json()["id"]
    body = {"content": "what is it?", "images": [{"data": base64.b64encode(picture).decode()}]}
    assert client.post(f"/sessions/{session_id}/messages", json=body, headers=ALICE).is_success

    stored = next(b for b in transcript(client, session_id, headers=ALICE)[0]["content"] if b["type"] == "image")
    key = f"alice/{session_id}/images/{stored['id']}"
    assert objects(s3, bucket) == {key: picture}
    assert db_rows("SELECT data IS NULL, object_key FROM images") == [(True, key)]
    shown = client.get(f"/images/{stored['id']}", headers=ALICE)
    assert shown.status_code == 200 and shown.content == picture
    assert shown.headers["content-type"] == "image/png"
    assert client.get(f"/images/{stored['id']}", headers=BOB).status_code == 404
    assert base64.b64encode(picture).decode() in html_export(client, session_id)

    # Sent again by its id, the next run reads the bytes back from the bucket for the model.
    again = {"content": "and now?", "images": [{"id": stored["id"]}]}
    assert client.post(f"/sessions/{session_id}/messages", json=again, headers=ALICE).is_success
    resent = fake.contexts[1].messages[-1]
    assert isinstance(resent, UserMessage) and not isinstance(resent.content, str)
    assert base64.b64decode(cast(ImageContent, resent.content[1]).data) == picture


def test_rows_that_kept_their_bytes_before_the_bucket_still_read(client: TestClient) -> None:
    session_id = client.post("/sessions", json={}, headers=ALICE).json()["id"]
    picture = png()
    db_rows(
        "INSERT INTO output_files (id, user_id, session_id, name, mime_type, size, sha256, data, created_at) "
        "VALUES ('o1', 'alice', $1, 'old.png', 'image/png', $2, '', $3, now())",
        session_id,
        len(picture),
        picture,
    )
    db_rows(
        "INSERT INTO images (id, user_id, session_id, mime_type, size, data, created_at) "
        "VALUES ('i1', 'alice', $1, 'image/png', $2, $3, now())",
        session_id,
        len(picture),
        picture,
    )

    assert client.get("/outputs/o1", headers=ALICE).content == picture
    assert client.get("/images/i1", headers=ALICE).content == picture


def test_a_file_missing_from_the_bucket_reads_as_gone(
    client: TestClient, fake: FakeProvider, tmp_path: Path, s3: Any, bucket: str
) -> None:
    block = show(client, fake, tmp_path, "chart.png", png())
    session_id = block["session_id"]
    fake.replies = [text_reply("Seen.")]
    body = {"content": "and this?", "images": [{"data": base64.b64encode(png()).decode()}]}
    assert client.post(f"/sessions/{session_id}/messages", json=body, headers=ALICE).is_success
    [(image_id,)] = db_rows("SELECT id FROM images")
    for key in objects(s3, bucket):
        s3.delete_object(Bucket=bucket, Key=key)

    gone = client.get(f"/outputs/{block['id']}", headers=ALICE)
    assert gone.status_code == 404 and gone.json()["detail"] == "This file no longer exists."
    assert client.get(f"/images/{image_id}", headers=ALICE).status_code == 404
    # The next run sends a short note in the picture's place, never an empty image.
    fake.replies = [text_reply("Fine.")]
    assert client.post(f"/sessions/{session_id}/messages", json={"content": "again"}, headers=ALICE).is_success
    with_blocks = [
        m.content for m in fake.contexts[-1].messages if isinstance(m, UserMessage) and isinstance(m.content, list)
    ]
    assert TextContent(text=LOST_IMAGE) in with_blocks[-1]


@pytest.mark.usefixtures("s3")
def test_an_unreachable_bucket_keeps_the_bytes_in_the_row_instead(
    tmp_path: Path, fake: FakeProvider, bucket: str, capsys: pytest.CaptureFixture[str]
) -> None:
    # Nothing listens on port 9 here: every upload fails at once.
    with signed_in(bucket_settings(tmp_path, bucket, "http://127.0.0.1:9", metrics=True), fake) as client:
        block = show(client, fake, tmp_path, "notes.txt", b"kept anyway")
        assert client.get(f"/outputs/{block['id']}", headers=ALICE).content == b"kept anyway"

    assert db_rows("SELECT data, object_key FROM output_files") == [(b"kept anyway", None)]
    # Counted all the same, so the alarm on a failing bucket goes off before Postgres fills up.
    assert failures_counted(capsys.readouterr().out) == ["put"]


@pytest.mark.usefixtures("s3")
def test_a_bucket_that_fails_a_read_is_a_502_that_says_so(
    tmp_path: Path, fake: FakeProvider, bucket: str, capsys: pytest.CaptureFixture[str]
) -> None:
    with signed_in(bucket_settings(tmp_path, bucket, "http://127.0.0.1:9", metrics=True), fake) as client:
        session_id = client.post("/sessions", json={}, headers=ALICE).json()["id"]
        db_rows(
            "INSERT INTO output_files (id, user_id, session_id, name, mime_type, size, sha256, object_key, created_at) "
            "VALUES ('o1', 'alice', $1, 'a.txt', 'text/plain', 3, '', 'alice/x/outputs/o1', now())",
            session_id,
        )
        failed = client.get("/outputs/o1", headers=ALICE)

    assert failed.status_code == 502
    assert failed.json()["detail"] == "The file store didn't answer. Try again in a moment."
    assert failures_counted(capsys.readouterr().out) == ["get"]


@pytest.mark.anyio
async def test_a_file_refused_by_the_chats_cap_leaves_nothing_in_the_bucket(
    db_factory: async_sessionmaker[AsyncSession], s3: Any, bucket: str
) -> None:
    # Both saves fit when checked before uploading; then the lock lets one in at a time, and the second no longer fits.
    store = OutputStore(db_factory, max_session_bytes=1500, after_sum=lambda: asyncio.sleep(0.2))
    saves = [store.save(session_id="s1", user_id="local", path=f"{n}.txt", data=b"x" * 1000) for n in "ab"]

    results = await asyncio.gather(*saves, return_exceptions=True)

    [kept] = [r for r in results if isinstance(r, FileContent)]
    assert [type(r) for r in results if not isinstance(r, FileContent)] == [OutputLimitError]
    await until_keys(s3, bucket, {f"local/s1/outputs/{kept.id}"})


@pytest.mark.anyio
async def test_a_prompt_rolled_back_takes_its_pictures_out_of_the_bucket(
    db_factory: async_sessionmaker[AsyncSession], database_url: str, s3: Any, bucket: str
) -> None:
    picture = base64.b64encode(png()).decode()
    async with db_factory() as db:
        store = SessionStore(db, "local")
        session = await db.get(SessionRow, "s1")
        assert session is not None
        await release(db)
        # As a refused queueing does (ADR-037 §3): the prompt is saved in the run's transaction, which then fails.
        with pytest.raises(RuntimeError, match="refused"):
            async with db.begin():
                prompt = UserMessage(content=[ImageContent(data=picture, mime_type="image/png")])
                await store.append(session, prompt, commit=False)
                assert len(objects(s3, bucket)) == 1  # uploaded before its row is written
                raise RuntimeError("refused")

    await until_keys(s3, bucket, set())
    assert await pg._run(database_url, "SELECT count(*) FROM images") == [(0,)]


@pytest.mark.anyio
async def test_deleting_a_chat_deletes_its_files_from_the_bucket(
    db_factory: async_sessionmaker[AsyncSession], s3: Any, bucket: str
) -> None:
    async with db_factory() as db:
        db.add(SessionRow(id="s2", user_id="local", provider="fake", model="fake", system_prompt="", tools=[]))
        await db.commit()
    store = OutputStore(db_factory)
    kept = await store.save(session_id="s1", user_id="local", path="keep.txt", data=b"keep")
    await store.save(session_id="s2", user_id="local", path="drop.txt", data=b"drop")

    async with db_factory() as db:
        await SessionStore(db, "local").delete("s2")

    assert objects(s3, bucket) == {f"local/s1/outputs/{kept.id}": b"keep"}


def watch_reads(bucket: Bucket, watch: ConnectionWatch) -> list[int]:
    """Note how many database connections the calling task holds at each read of `bucket`; the list fills as it goes."""
    held: list[int] = []
    for name in ("open", "read"):
        call = getattr(bucket, name)

        # `call=call` binds this loop's method now; a plain closure would see the last one.
        async def watched(key: str, call: Any = call) -> Any:
            """The bucket's own method, after noting the caller's connections."""
            held.append(watch.holding())
            return await call(key)

        setattr(bucket, name, watched)
    return held


def test_reading_the_bucket_holds_no_database_connection(
    client: TestClient, fake: FakeProvider, tmp_path: Path, one_connection_per_task: ConnectionWatch
) -> None:
    # The bucket may take 30 s to answer: a request holding its connection meanwhile, times a few users, would leave
    # none for anyone else (ADR-074).
    block = show(client, fake, tmp_path, "chart.png", png())
    session_id = block["session_id"]
    fake.replies = [text_reply("Seen.")]
    body = {"content": "and this?", "images": [{"data": base64.b64encode(png()).decode()}]}
    assert client.post(f"/sessions/{session_id}/messages", json=body, headers=ALICE).is_success
    [(image_id,)] = db_rows("SELECT id FROM images")
    held = watch_reads(cast(FastAPI, client.app).state.db_factory.kw["info"][BUCKET_INFO], one_connection_per_task)

    assert client.get(f"/outputs/{block['id']}", headers=ALICE).content == png()
    assert client.get(f"/images/{image_id}", headers=ALICE).content == png()
    assert client.get(f"/sessions/{session_id}/export", params={"format": "html"}, headers=ALICE).is_success
    # The next run reads the picture back for the model.
    fake.replies = [text_reply("Fine.")]
    assert client.post(f"/sessions/{session_id}/messages", json={"content": "again"}, headers=ALICE).is_success

    assert len(held) >= 4 and held == [0] * len(held)


def test_without_a_bucket_the_bytes_stay_in_their_rows(tmp_path: Path, fake: FakeProvider) -> None:
    with signed_in(Settings(_env_file=None, data_dir=tmp_path, supabase_url=SUPABASE_URL), fake) as client:
        block = show(client, fake, tmp_path, "notes.txt", b"in the row")
        assert client.get(f"/outputs/{block['id']}", headers=ALICE).content == b"in the row"

    assert db_rows("SELECT data, object_key FROM output_files") == [(b"in the row", None)]
