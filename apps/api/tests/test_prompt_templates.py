"""Prompt templates and slash commands (ADR-044): argument syntax, per-user templates, skills and expansion."""

import asyncio
from collections.abc import Iterator
from pathlib import Path
from typing import cast

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from sqlmodel import select
from test_auth import SUPABASE_URL, FixedKeys, auth, make_token

from agentspace.agent.prompt_templates import (
    ExpansionTooLongError,
    MissingArgumentsError,
    argument_hint,
    expand_template,
    parse_args,
    parse_command,
)
from agentspace.api import prompt_templates as templates_api
from agentspace.auth import TokenVerifier
from agentspace.config import Settings
from agentspace.main import create_app
from agentspace.session.db import create_engine, session_factory
from agentspace.session.models import PromptTemplateRow, UserRow

ALICE = auth(make_token(sub="alice"))
BOB = auth(make_token(sub="bob"))
# A cap no ordinary test comes near.
BIG = 1_000_000

# --- What counts as a command (§4) ---


def test_a_command_is_a_slash_and_a_name_at_the_very_start() -> None:
    assert parse_command("/review src/app.py") == ("review", "src/app.py")
    assert parse_command("/review") == ("review", "")
    assert parse_command("/fix-tests\nthe login test") == ("fix-tests", "the login test")
    assert parse_command("/skill:pdf-tools read a.pdf") == ("skill:pdf-tools", "read a.pdf")


def test_paths_leading_spaces_and_mid_text_slashes_are_plain_text() -> None:
    assert parse_command("/etc/hosts is broken") is None
    assert parse_command(" /review") is None
    assert parse_command("please /review") is None
    assert parse_command("/") is None
    assert parse_command("/Review") is None


# --- Splitting arguments (pi's parseCommandArgs) ---


def test_arguments_split_on_spaces_and_quotes_group_words() -> None:
    assert parse_args("a \"two words\" 'three more words'  b") == ["a", "two words", "three more words", "b"]
    assert parse_args("") == []
    assert parse_args("don't stop") == ["don't", "stop"]


def test_an_unclosed_quote_is_kept_as_text() -> None:
    assert parse_args('"open quote') == ['"open', "quote"]


# --- Substitution (§3) ---


def test_positional_arguments_and_all_arguments_are_substituted() -> None:
    assert expand_template("Review $1 for $2.", "app.py bugs", BIG) == "Review app.py for bugs."
    assert expand_template("Do: $ARGUMENTS", "a  b", BIG) == "Do: a  b"
    assert expand_template("Do: $@", "a b", BIG) == "Do: a b"


def test_a_missing_argument_refuses_the_command_with_its_usage() -> None:
    with pytest.raises(MissingArgumentsError) as caught:
        expand_template("Review $1 for $2.", "app.py", BIG)
    assert caught.value.needed == 2 and caught.value.given == 1
    assert caught.value.usage == "<1> <2>"


def test_a_default_makes_an_argument_optional() -> None:
    assert expand_template("Review $1 for ${2:-anything odd}.", "app.py", BIG) == "Review app.py for anything odd."
    assert expand_template("Focus: ${ARGUMENTS:-everything}", "", BIG) == "Focus: everything"
    assert expand_template("Focus: ${ARGUMENTS:-everything}", "tests", BIG) == "Focus: tests"


def test_extra_arguments_go_into_the_last_placeholder() -> None:
    assert expand_template("Translate $1", "hello big world", BIG) == "Translate hello big world"
    assert expand_template("$1 then $2", "a b c", BIG) == "a then b c"


def test_extra_arguments_stay_put_when_the_body_shows_them_all() -> None:
    assert expand_template("$1 | $ARGUMENTS", "a b c", BIG) == "a | a b c"


def test_a_body_without_placeholders_gets_the_arguments_after_a_blank_line() -> None:
    assert expand_template("Write tests.", "for login", BIG) == "Write tests.\n\nfor login"
    assert expand_template("Write tests.", "", BIG) == "Write tests."


def test_an_escaped_dollar_is_literal() -> None:
    assert expand_template(r"Costs \$5, ask $1", "why", BIG) == "Costs $5, ask why"


def test_argument_text_is_never_expanded_again() -> None:
    assert expand_template("Say $1", "$2", BIG) == "Say $2"


def test_an_expansion_stops_as_soon_as_it_passes_the_cap() -> None:
    # 3,000 copies of a 100,000-character argument would be 300 MB if built before checking.
    with pytest.raises(ExpansionTooLongError):
        expand_template("$ARGUMENTS" * 3_000, "x" * 100_000, max_chars=100_000)
    assert expand_template("$1 $1", "ab", max_chars=5) == "ab ab"
    with pytest.raises(ExpansionTooLongError):
        expand_template("$1 $1", "ab", max_chars=4)
    with pytest.raises(ExpansionTooLongError):
        expand_template("Plain body", "more", max_chars=10)


def test_the_usage_hint_comes_from_the_placeholders() -> None:
    assert argument_hint("Review $1 for ${2:-x}") == "<1> [2]"
    assert argument_hint("Do $ARGUMENTS") == "[text]"
    assert argument_hint("Plain") == ""
    assert argument_hint(r"Costs \$5") == ""


# --- The API: templates per user, the menu, and expansion (§1, §2, §7) ---


@pytest.fixture
def client(tmp_path: Path) -> Iterator[TestClient]:
    """A signed-in app with one skill on the shelf; each request says who it is with ALICE or BOB."""
    skill = tmp_path / "skills" / "pdf-tools"
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text("---\nname: pdf-tools\ndescription: Read PDFs.\n---\nUse pdftotext.\n")
    settings = Settings(_env_file=None, data_dir=tmp_path, supabase_url=SUPABASE_URL)
    app = create_app(settings)
    app.state.auth = TokenVerifier(SUPABASE_URL, keys=FixedKeys())
    with TestClient(app) as client:
        yield client


def create(client: TestClient, who: dict[str, str], name: str = "review", body: str = "Review $1.", **extra: str):
    """POST a template and return the response."""
    return client.post("/prompt-templates", json={"name": name, "body": body, **extra}, headers=who)


def expand(client: TestClient, who: dict[str, str], text: str):
    """POST some composer text to the expand route and return the response."""
    return client.post("/commands/expand", json={"text": text}, headers=who)


def test_a_saved_template_is_listed_with_its_usage_hint(client: TestClient) -> None:
    saved = create(client, ALICE, body="Review $1 for ${2:-bugs}.", description="Code review")
    assert saved.status_code == 201
    assert saved.json()["argument_hint"] == "<1> [2]"
    [listed] = client.get("/prompt-templates", headers=ALICE).json()
    assert listed["name"] == "review" and listed["description"] == "Code review"


def test_a_template_expands_into_the_prompt_to_send(client: TestClient) -> None:
    create(client, ALICE, body="Review $1 for ${2:-bugs}.")
    response = expand(client, ALICE, '/review "src/app.py"')
    assert response.status_code == 200
    assert response.json() == {"text": "Review src/app.py for bugs.", "command": "review"}


def test_missing_arguments_refuse_the_command_with_its_usage(client: TestClient) -> None:
    create(client, ALICE, body="Review $1 for $2.")
    response = expand(client, ALICE, "/review app.py")
    assert response.status_code == 422
    assert response.json()["detail"] == "/review needs 2 arguments, got 1. Usage: /review <1> <2>"


def test_an_unknown_command_says_how_to_send_it_as_text(client: TestClient) -> None:
    response = expand(client, ALICE, "/nope do it")
    assert response.status_code == 404
    assert response.json()["detail"] == (
        "No command /nope. Type / to see yours, or start the message with a space to send it as text."
    )


def test_text_that_is_not_a_command_is_refused_by_expand(client: TestClient) -> None:
    assert expand(client, ALICE, "/etc/hosts is broken").status_code == 422


def test_templates_are_per_user_and_another_users_is_a_404(client: TestClient) -> None:
    alices = create(client, ALICE).json()
    assert client.get("/prompt-templates", headers=BOB).json() == []
    assert expand(client, BOB, "/review x").status_code == 404
    missing = client.patch("/prompt-templates/nope", json={"body": "x"}, headers=BOB)
    theirs = client.patch(f"/prompt-templates/{alices['id']}", json={"body": "x"}, headers=BOB)
    assert theirs.status_code == missing.status_code == 404
    assert theirs.json() == missing.json()
    assert client.delete(f"/prompt-templates/{alices['id']}", headers=BOB).status_code == 404
    # Bob can have his own /review.
    assert create(client, BOB).status_code == 201


def test_a_duplicate_name_is_a_409_on_create_and_on_rename(client: TestClient) -> None:
    create(client, ALICE, name="review")
    other = create(client, ALICE, name="fix").json()
    assert create(client, ALICE, name="review").status_code == 409
    renamed = client.patch(f"/prompt-templates/{other['id']}", json={"name": "review"}, headers=ALICE)
    assert renamed.status_code == 409
    assert renamed.json()["detail"] == "You already have a template called /review."


def test_names_bodies_and_descriptions_are_checked(client: TestClient) -> None:
    for name in ["Review", "two words", "a--b", "-a", "skill:x", "x" * 33, ""]:
        assert create(client, ALICE, name=name).status_code == 422, name
    assert create(client, ALICE, body="").status_code == 422
    assert create(client, ALICE, body="x" * 10_001).status_code == 422
    assert create(client, ALICE, description="x" * 201).status_code == 422


def test_a_user_can_save_at_most_the_limit(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(templates_api, "MAX_TEMPLATES", 2)
    assert create(client, ALICE, name="a").status_code == 201
    assert create(client, ALICE, name="b").status_code == 201
    refused = create(client, ALICE, name="c")
    assert refused.status_code == 409
    assert "at most 2" in refused.json()["detail"]
    # The limit is per user.
    assert create(client, BOB, name="a").status_code == 201


def test_a_template_can_be_edited_and_deleted(client: TestClient) -> None:
    saved = create(client, ALICE).json()
    changed = client.patch(
        f"/prompt-templates/{saved['id']}", json={"name": "check", "body": "Check $ARGUMENTS"}, headers=ALICE
    )
    assert changed.status_code == 200
    assert changed.json()["argument_hint"] == "[text]"
    assert expand(client, ALICE, "/check it all").json()["text"] == "Check it all"
    assert client.delete(f"/prompt-templates/{saved['id']}", headers=ALICE).status_code == 204
    assert client.get("/prompt-templates", headers=ALICE).json() == []


def test_the_menu_lists_templates_then_skills(client: TestClient) -> None:
    create(client, ALICE, name="review", body="Look closely at $1.\nThen report.")
    menu = client.get("/commands", headers=ALICE).json()
    assert menu == [
        {"name": "review", "description": "Look closely at $1.", "kind": "template", "argument_hint": "<1>"},
        {"name": "skill:pdf-tools", "description": "Read PDFs.", "kind": "skill", "argument_hint": ""},
    ]


def test_a_skill_command_expands_into_its_instructions_and_the_typed_text(client: TestClient, tmp_path: Path) -> None:
    response = expand(client, ALICE, "/skill:pdf-tools read report.pdf")
    assert response.status_code == 200
    skill_dir = (tmp_path / "skills" / "pdf-tools").resolve()
    assert response.json()["text"] == (
        f'<skill name="pdf-tools" location="{skill_dir / "SKILL.md"}">\n'
        f"References are relative to {skill_dir}.\n\nUse pdftotext.\n</skill>\n\nread report.pdf"
    )
    assert expand(client, ALICE, "/skill:missing").status_code == 404


def test_an_expansion_past_the_cap_is_refused(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(templates_api, "MAX_EXPANDED_CHARS", 50)
    create(client, ALICE, body="$ARGUMENTS")
    response = expand(client, ALICE, "/review " + "x" * 60)
    assert response.status_code == 422
    assert "too long" in response.json()["detail"]


@pytest.mark.anyio
async def test_a_create_waits_for_one_in_flight_so_both_cant_pass_the_limit(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(templates_api, "MAX_TEMPLATES", 1)
    assert client.get("/prompt-templates", headers=ALICE).status_code == 200  # saves Alice's user row
    app = cast(FastAPI, client.app)
    # Its own engine: asyncpg connections belong to the event loop that opened them.
    engine = create_engine(app.state.settings.database_url)
    make = session_factory(engine)
    try:
        async with make() as first, make() as second:
            # The first create is mid-flight: it holds Alice's lock and has added a row it hasn't committed.
            await first.exec(select(UserRow).where(UserRow.id == "alice").with_for_update())
            first.add(PromptTemplateRow(user_id="alice", name="a", body="A"))
            await first.flush()

            async def second_create() -> object:
                """The second request, in a task of its own as on a server, with its own connection."""
                alice = await second.get(UserRow, "alice")
                assert alice is not None
                body = templates_api.PromptTemplateCreate(name="b", body="B")
                return await templates_api.create_template(body, second, alice)

            racing = asyncio.create_task(second_create())
            await asyncio.sleep(0.3)
            assert not racing.done(), "the second create should wait for the first one's lock"
            await first.commit()
            with pytest.raises(HTTPException) as refused:
                await racing
            assert refused.value.status_code == 409
    finally:
        await engine.dispose()
