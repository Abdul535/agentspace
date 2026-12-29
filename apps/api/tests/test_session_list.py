"""The chat list (ADR-076, scaling to-do #4): a page at a time with only what a row shows, searched on the server, and a
tiny status the web app polls instead of the list."""

import base64
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, cast

import pg
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pg import db_rows
from test_auth import SUPABASE_URL, FixedKeys, auth, make_token

from agentspace.auth import TokenVerifier
from agentspace.config import Settings
from agentspace.main import create_app
from agentspace.session.models import LOCAL_USER_ID
from agentspace.session.store import SessionStore

ROW_FIELDS = {"id", "title", "updated_at", "branched_at", "kind", "cursor"}
"""Everything a list row carries: no system prompt, tools or transcript."""
LONG_AGO = datetime(2026, 1, 1, tzinfo=UTC)


@pytest.fixture
def client(tmp_path: Path) -> Iterator[TestClient]:
    """The app in local mode with no worker inside, so a run stays as the test marks it."""
    with TestClient(create_app(Settings(_env_file=None, data_dir=tmp_path, embedded_worker=False))) as client:
        yield client


def seed(
    count: int, *, title: str | None = "Chat {i}", start: datetime = LONG_AGO, user: str = LOCAL_USER_ID
) -> list[str]:
    """`count` chats for `user`, active a minute apart from `start`, written straight to the database (faster than
    the API for hundreds); their ids, the most recently active first, as the list orders them."""
    rows = db_rows(
        "INSERT INTO sessions (id, user_id, title, provider, model, system_prompt, tools, thinking_level,"
        " created_at, updated_at)"
        " SELECT md5(random()::text), $1, replace($2, '{i}', i::text), 'openrouter', 'some/model', 'Be brief.',"
        " '[]'::jsonb, 'off', $3::timestamptz + i * interval '1 minute', $3::timestamptz + i * interval '1 minute'"
        " FROM generate_series(1, $4) AS i RETURNING id, updated_at",
        user,
        title,
        start,
        count,
    )
    return [session_id for session_id, _ in sorted(rows, key=lambda row: row[1], reverse=True)]


def page(client: TestClient, **params: Any) -> list[dict[str, Any]]:
    """One page of the chat list."""
    response = client.get("/sessions", params=params)
    assert response.status_code == 200, response.text
    return response.json()


def every_page(client: TestClient, **params: Any) -> list[list[dict[str, Any]]]:
    """The whole list, a page at a time, following each page's last cursor until a short page."""
    pages = [page(client, **params)]
    while len(pages[-1]) == params["limit"]:
        pages.append(page(client, **params, cursor=pages[-1][-1]["cursor"]))
    return pages


def ids(chats: list[dict[str, Any]]) -> list[str]:
    """The chats' ids, in order."""
    return [chat["id"] for chat in chats]


def status(client: TestClient, **headers: str) -> dict[str, Any]:
    """`GET /sessions/status`."""
    response = client.get("/sessions/status", headers=headers)
    assert response.status_code == 200, response.text
    return response.json()


def test_the_list_comes_most_recent_first_a_page_at_a_time_with_only_what_a_row_shows(client: TestClient) -> None:
    newest_first = seed(7)
    pages = every_page(client, limit=3)
    assert [len(p) for p in pages] == [3, 3, 1]
    assert [chat_id for p in pages for chat_id in ids(p)] == newest_first
    assert all(set(chat) == ROW_FIELDS for p in pages for chat in p)


def test_a_page_holds_the_same_number_of_chats_however_many_a_user_has(client: TestClient) -> None:
    seed(60)
    small = client.get("/sessions")
    seed(500, start=LONG_AGO + timedelta(days=1))
    big = client.get("/sessions")
    assert len(small.json()) == len(big.json()) == 50
    # Rows of the same shape: the answer doesn't grow with the user's chats (titles differ by a digit or two).
    assert abs(len(big.content) - len(small.content)) < 500


def test_chats_active_at_the_same_moment_each_come_exactly_once(client: TestClient) -> None:
    every_id = seed(9)
    db_rows("UPDATE sessions SET updated_at = $1", LONG_AGO)
    listed = [chat_id for p in every_page(client, limit=2) for chat_id in ids(p)]
    assert sorted(listed) == sorted(every_id)


def test_the_next_page_still_follows_on_when_the_chat_it_starts_after_was_archived(client: TestClient) -> None:
    newest_first = seed(6)
    first = page(client, limit=3)
    assert client.post(f"/sessions/{first[-1]['id']}/archive").status_code == 204
    assert ids(page(client, limit=3, cursor=first[-1]["cursor"])) == newest_first[3:]


def test_archived_chats_and_subagents_chats_stay_off_the_list(client: TestClient) -> None:
    kept, archived, parent = seed(3)
    child = seed(1, start=LONG_AGO + timedelta(days=1))[0]
    db_rows("UPDATE sessions SET parent_session_id = $1 WHERE id = $2", parent, child)
    assert client.post(f"/sessions/{archived}/archive").status_code == 204
    assert ids(page(client)) == [kept, parent]


def test_search_finds_a_chat_by_its_title_even_far_down_the_list(client: TestClient) -> None:
    (budget,) = seed(1, title="Quarterly budget review", start=LONG_AGO - timedelta(days=1))
    seed(120)
    assert budget not in ids(page(client))
    assert ids(page(client, search="BUDGET")) == [budget]
    assert ids(page(client, search="  quarterly budget  ")) == [budget]
    # It pages like the whole list does.
    pages = every_page(client, search="Chat 1", limit=10)
    assert sum(len(p) for p in pages) == len([i for i in range(1, 121) if str(i).startswith("1")])


def test_search_takes_wildcards_literally_and_finds_untitled_chats_by_the_name_they_show(client: TestClient) -> None:
    (percent,) = seed(1, title="100% done")
    seed(1, title="100 percent done")
    (snake,) = seed(1, title="snake_case notes")
    seed(1, title="snakeXcase notes")
    (untitled,) = seed(1, title=None)
    assert ids(page(client, search="%")) == [percent]
    assert ids(page(client, search="e_c")) == [snake]
    # The web app shows a chat with no title as "Untitled chat"; searching what it shows finds it.
    assert ids(page(client, search="untitled")) == [untitled]
    assert page(client, search="nothing like it") == []


def test_no_chats_is_an_empty_page_and_a_quiet_status(client: TestClient) -> None:
    assert page(client) == []
    quiet = status(client)
    assert quiet["running"] == [] and quiet["awaiting_approval"] == []


@pytest.mark.parametrize(
    "params",
    [
        {"cursor": "not a cursor"},
        {"cursor": base64.urlsafe_b64encode(b"yesterday|abc").decode()},
        {"cursor": base64.urlsafe_b64encode(b"2026-01-01T00:00:00|abc").decode()},  # no time zone
        {"cursor": "x" * 300},
        {"limit": 0},
        {"limit": 101},
        {"search": "x" * 201},
    ],
)
def test_a_malformed_cursor_or_an_out_of_range_size_is_refused(client: TestClient, params: dict[str, Any]) -> None:
    seed(2)
    response = client.get("/sessions", params=params)
    assert response.status_code == 422


def test_status_names_the_chats_that_run_and_those_waiting_for_an_answer(client: TestClient) -> None:
    waiting, running, idle = seed(3)
    waiting_run = pg.mark_running(waiting)
    pg.mark_running(running)
    db_rows("UPDATE runs SET awaiting_approval = true WHERE id = $1", waiting_run)
    now = status(client)
    assert sorted(now["running"]) == sorted([waiting, running])
    assert now["awaiting_approval"] == [waiting]
    assert idle not in now["running"]


def test_a_subagents_run_shows_as_its_parents_and_leaves_the_list_version_alone(client: TestClient) -> None:
    # A subagent's chat has a run of its own while its parent's runs; the list has no row for it to mark.
    parent, child = seed(2)
    db_rows("UPDATE sessions SET parent_session_id = $1 WHERE id = $2", parent, child)
    pg.mark_running(parent)
    before = status(client)
    db_rows("UPDATE runs SET awaiting_approval = true WHERE id = $1", pg.mark_running(child))
    after = status(client)
    assert after["running"] == [parent]
    assert after["awaiting_approval"] == []
    assert after["list_version"] == before["list_version"]


def test_the_list_version_moves_with_the_list_but_not_with_a_running_chats_own_messages(client: TestClient) -> None:
    def version() -> str:
        """The status's list version now."""
        return status(client)["list_version"]

    empty = version()
    chat = client.post("/sessions", json={}).json()["id"]
    other = client.post("/sessions", json={}).json()["id"]
    made = version()
    assert made != empty

    run_id = pg.mark_running(chat)
    started = version()
    # A run saves each message as it goes, which moves its chat's activity on: no reason to fetch the list again.
    db_rows("UPDATE sessions SET updated_at = now() WHERE id = $1", chat)
    assert version() == started

    # Its end is: the chat may have moved and been named meanwhile.
    pg.mark_done(run_id)
    ended = version()
    assert ended != started

    assert client.post(f"/sessions/{other}/archive").status_code == 204
    assert version() != ended


def test_naming_a_chat_moves_the_list_version_even_after_its_run_ended(client: TestClient) -> None:
    # The first prompt names the chat after its run is queued; a quick run can end before the name is saved.
    chat = client.post("/sessions", json={}).json()["id"]
    before = status(client)["list_version"]

    async def name_it() -> None:
        """Name the chat as the first prompt does."""
        # TS: cast() is `as FastAPI`: TestClient types `app` as any ASGI app, ours is a FastAPI one.
        async with cast(FastAPI, client.app).state.db_factory() as db:
            store = SessionStore(db, LOCAL_USER_ID)
            session = await store.get(chat)
            assert session is not None
            await store.set_title(session, "Plan the launch")

    assert client.portal is not None
    client.portal.call(name_it)
    assert status(client)["list_version"] != before
    assert page(client)[0]["title"] == "Plan the launch"


@pytest.fixture
def signed_in(tmp_path: Path) -> Iterator[TestClient]:
    """The app with sign-in on and no worker inside; each request says who it is."""
    settings = Settings(_env_file=None, data_dir=tmp_path, supabase_url=SUPABASE_URL, embedded_worker=False)
    app = create_app(settings)
    app.state.auth = TokenVerifier(SUPABASE_URL, keys=FixedKeys())
    with TestClient(app) as client:
        yield client


def test_each_user_lists_searches_and_polls_only_their_own_chats(signed_in: TestClient) -> None:
    alice, bob = auth(make_token(sub="alice")), auth(make_token(sub="bob"))
    alices = signed_in.post("/sessions", json={"title": "Alice's plan"}, headers=alice).json()["id"]
    bobs = signed_in.post("/sessions", json={"title": "Bob's plan"}, headers=bob).json()["id"]
    pg.mark_running(alices)

    assert ids(signed_in.get("/sessions", params={"search": "plan"}, headers=bob).json()) == [bobs]
    assert status(signed_in, **bob)["running"] == []
    assert status(signed_in, **alice)["running"] == [alices]
    # A cursor from Alice's list shows Bob nothing of hers.
    cursor = signed_in.get("/sessions", headers=alice).json()[0]["cursor"]
    assert signed_in.get("/sessions", params={"cursor": cursor}, headers=bob).json() == []


def test_status_needs_a_sign_in_like_every_other_route(signed_in: TestClient) -> None:
    assert signed_in.get("/sessions/status").status_code == 401
