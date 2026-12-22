"""A user's own skills (ADR-069): saved per user, listed and read next to the built-in ones, by runs too."""

import asyncio
from collections.abc import Iterator
from pathlib import Path
from typing import cast

import pytest
from fakes import use_fakes
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from sqlmodel import select
from test_auth import SUPABASE_URL, FixedKeys, auth, make_token
from test_skills import make_skill
from transcript import transcript

from agentspace.agent.skills import load_skills, read_skill_body
from agentspace.ai.messages import ToolCall
from agentspace.ai.providers.fake import FakeProvider, text_reply, tool_reply
from agentspace.api import skills as skills_api
from agentspace.auth import TokenVerifier
from agentspace.config import Settings
from agentspace.main import create_app
from agentspace.session.db import create_engine, session_factory
from agentspace.session.models import UserRow
from agentspace.skills.models import SkillRow
from agentspace.skills.shelf import USER_SKILLS_DIR, load_shelf, skill_file_text

ALICE = auth(make_token(sub="alice"))
BOB = auth(make_token(sub="bob"))

MEETING_NOTES = {
    "name": "meeting-notes",
    "description": "Use when the user asks to write up meeting notes: our house format.",
    "body": "# Meeting notes\n\nStart with `Status: DRAFT`.\n",
}


@pytest.fixture
def client(tmp_path: Path) -> Iterator[TestClient]:
    """A signed-in app with one built-in skill; each request says who it is with ALICE or BOB."""
    make_skill(tmp_path / "skills" / "pdf-tools", "name: pdf-tools\ndescription: Read PDFs.", body="Use pdftotext.\n")
    app = create_app(Settings(_env_file=None, data_dir=tmp_path, supabase_url=SUPABASE_URL))
    app.state.auth = TokenVerifier(SUPABASE_URL, keys=FixedKeys())
    with TestClient(app) as client:
        yield client


def create(client: TestClient, who: dict[str, str], **fields: str):
    """POST a skill (the meeting-notes one, with `fields` changed) and return the response."""
    return client.post("/skills", json={**MEETING_NOTES, **fields}, headers=who)


def test_a_saved_skill_is_listed_as_yours_next_to_the_built_in_ones(client: TestClient) -> None:
    saved = create(client, ALICE, body="  # Meeting notes\n\nStart with `Status: DRAFT`.\n\n")
    assert saved.status_code == 201
    assert saved.json()["body"] == "# Meeting notes\n\nStart with `Status: DRAFT`."

    listing = client.get("/skills", headers=ALICE).json()
    assert [(s["name"], s["source"]) for s in listing["skills"]] == [
        ("meeting-notes", "user"),
        ("pdf-tools", "built-in"),
    ]
    detail = client.get("/skills/meeting-notes", headers=ALICE).json()
    assert detail["source"] == "user" and detail["files"] == ["SKILL.md"]
    assert detail["content"] == "# Meeting notes\n\nStart with `Status: DRAFT`.\n"
    assert "<name>meeting-notes</name>" in detail["prompt_entry"]


def test_skills_are_per_user_and_another_users_is_a_404(client: TestClient) -> None:
    create(client, ALICE)
    assert [s["name"] for s in client.get("/skills", headers=BOB).json()["skills"]] == ["pdf-tools"]
    assert client.get("/skills/meeting-notes", headers=BOB).status_code == 404
    missing = client.patch("/skills/nope", json={"body": "x"}, headers=BOB)
    theirs = client.patch("/skills/meeting-notes", json={"body": "x"}, headers=BOB)
    assert theirs.status_code == missing.status_code == 404
    assert client.delete("/skills/meeting-notes", headers=BOB).status_code == 404
    # Bob can have his own skill of that name, and the two stay apart.
    assert create(client, BOB, body="Bob's way.").status_code == 201
    assert client.get("/skills/meeting-notes", headers=ALICE).json()["content"].startswith("# Meeting notes")
    assert client.get("/skills/meeting-notes", headers=BOB).json()["content"] == "Bob's way.\n"


def test_a_taken_name_is_a_409_whether_yours_or_built_in(client: TestClient) -> None:
    assert create(client, ALICE).status_code == 201
    again = create(client, ALICE)
    assert again.status_code == 409 and again.json()["detail"] == "You already have a skill called 'meeting-notes'."
    built_in = create(client, ALICE, name="pdf-tools")
    assert built_in.status_code == 409 and "built-in" in built_in.json()["detail"]


def test_bad_fields_are_refused(client: TestClient) -> None:
    for fields in (
        {"name": "Meeting Notes"},
        {"name": "two--hyphens"},
        {"name": "a" * 65},
        {"description": "   "},
        {"description": "x" * 1025},
        {"body": "\n\n"},
        {"body": "x" * 50_001},
    ):
        assert create(client, ALICE, **fields).status_code == 422, fields
    assert client.get("/skills", headers=ALICE).json()["skills"][0]["name"] == "pdf-tools"


def test_built_in_skills_cant_be_changed_or_deleted(client: TestClient) -> None:
    patched = client.patch("/skills/pdf-tools", json={"body": "Mine now."}, headers=ALICE)
    assert patched.status_code == 403 and "built-in" in patched.json()["detail"]
    assert client.delete("/skills/pdf-tools", headers=ALICE).status_code == 403
    assert client.get("/skills/pdf-tools", headers=ALICE).json()["content"] == "Use pdftotext.\n"


def test_editing_a_skill_rewrites_its_file_and_deleting_takes_it_away(client: TestClient) -> None:
    create(client, ALICE)
    changed = client.patch("/skills/meeting-notes", json={"description": "Notes, our way."}, headers=ALICE)
    assert changed.status_code == 200
    assert changed.json()["description"] == "Notes, our way."
    assert changed.json()["body"].startswith("# Meeting notes")  # unsent fields stay
    detail = client.get("/skills/meeting-notes", headers=ALICE).json()
    assert "<description>Notes, our way.</description>" in detail["prompt_entry"]

    assert client.delete("/skills/meeting-notes", headers=ALICE).status_code == 204
    assert client.get("/skills/meeting-notes", headers=ALICE).status_code == 404
    assert client.delete("/skills/meeting-notes", headers=ALICE).status_code == 404


def test_the_per_user_limit_is_a_409(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(skills_api, "MAX_USER_SKILLS", 1)
    assert create(client, ALICE).status_code == 201
    full = create(client, ALICE, name="another")
    assert full.status_code == 409 and "at most 1 skills" in full.json()["detail"]
    # The limit is per user.
    assert create(client, BOB).status_code == 201


@pytest.mark.anyio
async def test_a_save_waits_for_one_in_flight_so_both_cant_pass_the_limit(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(skills_api, "MAX_USER_SKILLS", 1)
    assert client.get("/skills", headers=ALICE).status_code == 200  # saves Alice's user row
    app = cast(FastAPI, client.app)
    # Its own engine: asyncpg connections belong to the event loop that opened them.
    engine = create_engine(app.state.settings.database_url)
    make = session_factory(engine)
    try:
        async with make() as first, make() as second:
            # The first save is mid-flight: it holds Alice's lock and has added a row it hasn't committed.
            await first.exec(select(UserRow).where(UserRow.id == "alice").with_for_update())
            first.add(SkillRow(user_id="alice", name="first", description="d", body="b"))
            await first.flush()

            async def second_save() -> object:
                """The second request, in a task of its own as on a server, with its own connection."""
                alice = await second.get(UserRow, "alice")
                assert alice is not None
                body = skills_api.SkillCreate(name="second", description="d", body="b")
                return await skills_api.create_skill(body, second, alice, app.state.settings)

            racing = asyncio.create_task(second_save())
            await asyncio.sleep(0.3)
            assert not racing.done(), "the second save should wait for the first one's lock"
            await first.commit()
            with pytest.raises(HTTPException) as refused:
                await racing
            assert refused.value.status_code == 409
    finally:
        await engine.dispose()


def test_a_run_lists_your_skill_and_the_model_can_read_it(tmp_path: Path) -> None:
    fake = FakeProvider([])
    app = create_app(Settings(_env_file=None, data_dir=tmp_path))
    use_fakes(app, provider=fake)
    with TestClient(app) as client:
        assert client.post("/skills", json=MEETING_NOTES).status_code == 201
        location = client.get("/skills/meeting-notes").json()["location"]
        session_id = client.post("/sessions", json={}).json()["id"]
        fake.replies = [
            tool_reply(ToolCall(id="c1", name="read", arguments={"path": location})),
            text_reply("Done."),
        ]
        client.post(f"/sessions/{session_id}/messages", json={"content": "Write up the meeting"})

        assert f"<location>{location}</location>" in fake.contexts[0].system_prompt
        tool_result = transcript(client, session_id)[2]
        assert tool_result["is_error"] is False and "Status: DRAFT" in tool_result["content"][0]["text"]


def test_a_saved_skill_can_be_granted_to_an_agent_and_used_with_slash_skill(tmp_path: Path) -> None:
    app = create_app(Settings(_env_file=None, data_dir=tmp_path))
    with TestClient(app) as client:
        client.post("/skills", json=MEETING_NOTES)
        options = client.get("/agents/options").json()
        assert "meeting-notes" in [s["name"] for s in options["skills"]]
        expanded = client.post("/commands/expand", json={"text": "/skill:meeting-notes today"})
        assert expanded.status_code == 200 and "Status: DRAFT" in expanded.json()["text"]


# --- The shelf (ADR-069 §2) ---------------------------------------------------------------------------------------


def shelf_with(tmp_path: Path, *rows: SkillRow):
    """Load alice's shelf after saving `rows` for her, on a database of its own."""
    settings = Settings(_env_file=None, data_dir=tmp_path)

    async def load():
        engine = create_engine(settings.database_url)
        try:
            async with session_factory(engine)() as db:
                db.add(UserRow(id="alice"))
                await db.commit()
                db.add_all(rows)
                await db.commit()
                return await load_shelf(db, settings, "alice")
        finally:
            await engine.dispose()

    return asyncio.run(load())


def test_your_skill_hides_a_built_in_one_of_the_same_name_and_says_so(tmp_path: Path) -> None:
    make_skill(tmp_path / "skills" / "meeting-notes", "description: The shipped way.")
    shelf = shelf_with(tmp_path, SkillRow(user_id="alice", **MEETING_NOTES))
    [skill] = shelf.skills
    assert skill.source == "user" and skill.description == MEETING_NOTES["description"]
    assert shelf.diagnostics == ["The built-in skill 'meeting-notes' is hidden by your own skill with the same name."]


def test_a_skill_that_cant_be_written_is_left_out_with_a_diagnostic(tmp_path: Path) -> None:
    # A file where the skill's folder should go: the write fails, the rest of the shelf still loads.
    folder = tmp_path / USER_SKILLS_DIR / "alice"
    folder.mkdir(parents=True)
    (folder / "meeting-notes").write_text("in the way")
    make_skill(tmp_path / "skills" / "pdf-tools", "description: Read PDFs.")
    shelf = shelf_with(
        tmp_path,
        SkillRow(user_id="alice", **MEETING_NOTES),
        SkillRow(user_id="alice", name="ok", description="d", body="b"),
    )
    assert [s.name for s in shelf.skills] == ["ok", "pdf-tools"]
    [problem] = shelf.diagnostics
    assert problem.startswith("Your skill 'meeting-notes' couldn't be loaded for this run")
    assert not list(folder.glob(".*.tmp"))  # no temp file left behind


def test_the_written_file_is_a_valid_skill_whatever_the_description_holds(tmp_path: Path) -> None:
    tricky = "Use when: the user says '---' or \"notes\" — even with a # or a {brace}."
    path = tmp_path / "meeting-notes" / "SKILL.md"
    path.parent.mkdir()
    path.write_text(skill_file_text("meeting-notes", tricky, "Do it.\n\n"))
    [skill], diagnostics = load_skills(tmp_path)
    assert diagnostics == []
    assert (skill.name, skill.description) == ("meeting-notes", tricky)
    assert read_skill_body(skill) == "Do it.\n"
