"""Sentry error reporting (ADR-096): off without a DSN; with one, errors arrive with no chat, key or request data."""

import json
import logging
import subprocess
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
import sentry_sdk
from fastapi import Depends, FastAPI, Request
from fastapi.testclient import TestClient
from sentry_sdk.envelope import Envelope
from sentry_sdk.transport import Transport
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from test_auth import SUPABASE_URL, FixedKeys, auth, make_token

from agentspace.auth import TokenVerifier, require_user
from agentspace.config import Settings
from agentspace.main import create_app
from agentspace.sentry import request_sampler, start_sentry

# A made-up DSN: the transport below stands in for the network, so nothing leaves the test.
DSN = "https://public@o1.ingest.sentry.io/1"
SECRET = "sk-or-v1-the-users-openrouter-key"
# A preview link's signed label (`preview/links.py`), the credential in a preview's host.
PREVIEW_LABEL = "a" * 52
CHAT_TEXT = "my bank password is hunter2"


class Captured(Transport):
    """Keeps every envelope the SDK would have sent, as plain JSON items."""

    def __init__(self) -> None:
        super().__init__()
        self.items: list[tuple[str, Any]] = []

    def capture_envelope(self, envelope: Envelope) -> None:
        for item in envelope.items:
            payload = item.payload.json
            if payload is None and item.payload.bytes:
                payload = json.loads(item.payload.bytes)
            self.items.append((item.type or "", payload))

    def of_type(self, kind: str) -> list[Any]:
        """Every payload of one item type: `event`, `log`, `span`."""
        return [payload for item_type, payload in self.items if item_type == kind]


@pytest.fixture
def sentry() -> Iterator[Captured]:
    """Sentry started as production starts it, sending to a `Captured` transport; stopped after the test."""
    captured = Captured()
    started = start_sentry(Settings(_env_file=None, SENTRY_DSN=DSN), "api", transport=captured)
    assert started
    yield captured
    sentry_sdk.get_client().close()
    # A client without a DSN: the integrations stay installed (they can't be removed) but send nothing.
    sentry_sdk.init(dsn=None, _experiments={"agent_setup_complete": True})


@pytest.fixture
def client(tmp_path: Path, sentry: Captured) -> Iterator[TestClient]:
    """The signed-in app, plus a route that fails while handling a secret, to see what a report carries."""
    app: FastAPI = create_app(Settings(_env_file=None, data_dir=tmp_path, supabase_url=SUPABASE_URL))
    app.state.auth = TokenVerifier(SUPABASE_URL, keys=FixedKeys())

    @app.post("/boom", dependencies=[Depends(require_user)])
    async def boom(body: dict[str, str]) -> None:
        """Holds the user's key in a variable when it fails, as a provider call would, after running a command."""
        api_key = body["key"]
        # As the agent's `bash` runs with the local backend: a command line can hold anything the user typed.
        subprocess.run(["echo", api_key], capture_output=True, check=True)
        raise RuntimeError(f"provider refused (key length {len(api_key)})")

    @app.get("/logs-an-error")
    async def logs_an_error() -> dict[str, str]:
        """Handles its own failure and logs it, as a crashed run does."""
        logging.getLogger("agentspace.runs").error("run run-1 crashed")
        logging.getLogger("agentspace.runs").warning("run run-1 retried")
        return {"status": "ok"}

    @app.get("/sql-error")
    async def sql_error(request: Request) -> dict[str, str]:
        """Logs a database error whose statement carried a chat's text, which Postgres also quotes back."""
        async with request.app.state.db_factory() as db:
            await db.exec(text("CREATE TEMP TABLE notes (body text UNIQUE)"))
            await db.exec(text("INSERT INTO notes VALUES (:body)"), params={"body": CHAT_TEXT})
            try:
                await db.exec(text("INSERT INTO notes VALUES (:body)"), params={"body": CHAT_TEXT})
            except IntegrityError:
                logging.getLogger("agentspace.runs").exception("saving a note failed")
        return {"status": "ok"}

    @app.get("/preview-error")
    async def preview_error() -> dict[str, str]:
        """Logs an error naming a preview's host, as the preview proxy might."""
        logging.getLogger("agentspace.preview").error("preview http://%s.localhost:8000 unreachable", PREVIEW_LABEL)
        return {"status": "ok"}

    with TestClient(app, raise_server_exceptions=False) as client:
        yield client


def test_no_dsn_starts_nothing() -> None:
    assert not start_sentry(Settings(_env_file=None, SENTRY_DSN=None), "api")
    assert not start_sentry(Settings(_env_file=None, SENTRY_DSN=""), "worker")
    assert not sentry_sdk.get_client().is_active()


def test_an_unhandled_error_is_reported_without_the_request_or_its_secrets(
    client: TestClient, sentry: Captured
) -> None:
    response = client.post(
        "/boom?code=oauth-code",
        json={"key": SECRET},
        headers=auth(make_token()) | {"Cookie": "sb-access-token=cookie-secret"},
    )
    assert response.status_code == 500
    sentry_sdk.flush()

    [event] = sentry.of_type("event")
    assert event["exception"]["values"][-1]["value"] == f"provider refused (key length {len(SECRET)})"
    assert event["tags"]["service"] == "api"
    assert event["environment"] == "development"
    # Who it hit, by id only.
    assert event["user"] == {"id": "user-1"}
    request = event["request"]
    assert "data" not in request
    assert "cookies" not in request
    assert not request.get("query_string")
    assert "env" not in request  # REMOTE_ADDR, the IP
    assert request["headers"].get("authorization") in (None, "[Filtered]")
    sent = json.dumps(sentry.items)
    for secret in (SECRET, "oauth-code", "cookie-secret", make_token()[:40], "a@example.com"):
        assert secret not in sent
    # No frame carries its variables.
    frames = event["exception"]["values"][-1]["stacktrace"]["frames"]
    assert frames and all("vars" not in frame for frame in frames)


def test_a_database_error_is_reported_without_the_values(client: TestClient, sentry: Captured) -> None:
    assert client.get("/sql-error").status_code == 200
    sentry_sdk.flush()

    [event] = sentry.of_type("event")
    assert "duplicate key value violates unique constraint" in json.dumps(event)
    assert CHAT_TEXT not in json.dumps(sentry.items)


def test_a_preview_link_is_never_sent(client: TestClient, sentry: Captured) -> None:
    assert client.get("/preview-error").status_code == 200
    sentry_sdk.flush()

    [event] = sentry.of_type("event")
    assert "[Filtered].localhost" in json.dumps(event)
    assert PREVIEW_LABEL not in json.dumps(sentry.items)


def test_a_logged_error_is_an_issue_and_a_warning_is_a_log(client: TestClient, sentry: Captured) -> None:
    assert client.get("/logs-an-error").status_code == 200
    sentry_sdk.flush()

    events = sentry.of_type("event")
    assert [event["logentry"]["message"] for event in events] == ["run run-1 crashed"]
    logs = [log["body"] for batch in sentry.of_type("log") for log in batch["items"]]
    assert "run run-1 retried" in logs


def test_only_requests_are_traced(client: TestClient, sentry: Captured) -> None:
    # One request: the test client's own requests carry the trace of the one before, which a browser's don't.
    assert client.get("/logs-an-error").status_code == 200
    sentry_sdk.flush()

    spans = [span for batch in sentry.of_type("span") for span in batch["items"]]
    # Each trace starts at a request: no startup or background query is a trace of its own.
    assert [span["name"] for span in spans if span.get("is_segment")] == ["/logs-an-error"]
    assert len({span["trace_id"] for span in spans}) == 1


def test_health_checks_are_never_traced_and_a_browsers_trace_is_followed() -> None:
    sample = request_sampler(0.1)

    def context(op: str, path: str, parent_sampled: bool | None = None) -> dict[str, Any]:
        """What the SDK passes the sampler as a trace starts."""
        return {"transaction_context": {"op": op, "data": {"url.path": path}}, "parent_sampled": parent_sampled}

    assert sample(context("http.server", "/sessions")) == 0.1
    assert sample(context("http.server", "/sessions", parent_sampled=True)) == 1.0
    assert sample(context("http.server", "/sessions", parent_sampled=False)) == 0.0
    assert sample(context("websocket.server", "/terminals/socket")) == 0.1
    assert sample(context("http.server", "/health", parent_sampled=True)) == 0.0
    preview = context("http.server", "/", parent_sampled=True)
    preview["transaction_context"]["data"]["url.full"] = f"http://{PREVIEW_LABEL}.localhost:8000/"
    assert sample(preview) == 0.0
    assert sample(context("db", "")) == 0.0
