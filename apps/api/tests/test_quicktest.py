"""The quicktest routes: todo CRUD and the number stream."""

import json
from collections.abc import Iterator
from pathlib import Path

import pytest
from fakes import use_fakes
from fastapi.testclient import TestClient
from test_auth import FixedKeys, auth, make_token, signed_in_app

from agentspace.ai.providers.fake import FakeProvider
from agentspace.config import Settings
from agentspace.main import create_app


@pytest.fixture
def client(tmp_path: Path) -> Iterator[TestClient]:
    app = create_app(Settings(_env_file=None, data_dir=tmp_path))
    use_fakes(app, provider=FakeProvider([]))
    with TestClient(app) as client:
        yield client


def test_todo_crud(client: TestClient) -> None:
    assert client.get("/quicktest/todos").json() == []

    created = client.post("/quicktest/todos", json={"title": "  buy milk  "})
    assert created.status_code == 201
    todo = created.json()
    assert todo["title"] == "buy milk" and todo["done"] is False

    url = f"/quicktest/todos/{todo['id']}"
    assert client.patch(url, json={"done": True}).json() == {**todo, "done": True}
    assert client.get(url).json()["title"] == "buy milk"
    assert client.get("/quicktest/todos").json() == [{**todo, "done": True}]

    assert client.delete(url).status_code == 204
    assert client.get(url).status_code == 404
    assert client.delete(url).status_code == 404


def test_todos_are_saved_in_the_database(tmp_path: Path, client: TestClient) -> None:
    todo = client.post("/quicktest/todos", json={"title": "survive a restart"}).json()
    # A second app is like the API restarting: only the database carries the todo over.
    app = create_app(Settings(_env_file=None, data_dir=tmp_path))
    use_fakes(app, provider=FakeProvider([]))
    with TestClient(app) as restarted:
        assert restarted.get("/quicktest/todos").json() == [todo]


def test_users_see_only_their_own_todos(tmp_path: Path) -> None:
    alice, bob = auth(make_token(sub="alice")), auth(make_token(sub="bob"))
    with signed_in_app(tmp_path, FixedKeys()) as client:
        todo = client.post("/quicktest/todos", json={"title": "alice's"}, headers=alice).json()
        url = f"/quicktest/todos/{todo['id']}"

        assert client.get("/quicktest/todos", headers=bob).json() == []
        assert client.get(url, headers=bob).status_code == 404
        assert client.patch(url, json={"done": True}, headers=bob).status_code == 404
        assert client.delete(url, headers=bob).status_code == 404
        assert client.get(url, headers=alice).json() == todo


def test_todo_refuses_a_blank_title(client: TestClient) -> None:
    assert client.post("/quicktest/todos", json={"title": "   "}).status_code == 422


def read_events(text: str) -> list[tuple[str, dict]]:
    """Each SSE event of a body as (id, parsed data)."""
    events = []
    for block in text.strip().split("\n\n"):
        fields = dict(line.split(": ", 1) for line in block.splitlines() if ": " in line)
        if "data" in fields:
            events.append((fields["id"], json.loads(fields["data"])))
    return events


def start_stream(client: TestClient, **headers: str) -> str:
    """Start a fast stream counting 5, 6, 7 and return its id."""
    created = client.post("/quicktest/streams", json={"number": 5, "count": 3, "delay_ms": 0}, headers=headers)
    assert created.status_code == 201
    return created.json()["id"]


def test_stream_counts_up_through_redis(client: TestClient) -> None:
    stream_id = start_stream(client)
    response = client.get(f"/quicktest/streams/{stream_id}/events")
    assert response.status_code == 200
    events = read_events(response.text)
    assert [data for _, data in events] == [
        {"index": 1, "value": 5},
        {"index": 2, "value": 6},
        {"index": 3, "value": 7},
    ]
    # Every event carries its Redis entry id, the bookmark a reconnect sends back.
    assert all(entry_id for entry_id, _ in events)


def test_stream_resumes_after_the_last_event_id(client: TestClient) -> None:
    stream_id = start_stream(client)
    url = f"/quicktest/streams/{stream_id}/events"
    first_id, _ = read_events(client.get(url).text)[0]

    resumed = read_events(client.get(url, headers={"Last-Event-ID": first_id}).text)
    assert [data["value"] for _, data in resumed] == [6, 7]


def test_stream_unknown_or_another_users_is_404(tmp_path: Path) -> None:
    alice, bob = auth(make_token(sub="alice")), auth(make_token(sub="bob"))
    with signed_in_app(tmp_path, FixedKeys()) as client:
        stream_id = start_stream(client, **alice)
        assert client.get(f"/quicktest/streams/{stream_id}/events", headers=bob).status_code == 404
        assert client.get("/quicktest/streams/nope/events", headers=alice).status_code == 404
        assert client.get(f"/quicktest/streams/{stream_id}/events", headers=alice).status_code == 200


def test_stream_refuses_a_count_out_of_range(client: TestClient) -> None:
    assert client.post("/quicktest/streams", json={"number": 1, "count": 0}).status_code == 422
    assert client.post("/quicktest/streams", json={"number": 1, "count": 101}).status_code == 422
