"""The `todo` tool (ADR-042): the model's task list, written whole and kept in the transcript."""

from collections.abc import Iterator
from pathlib import Path

import pytest
from fakes import use_fakes
from fastapi.testclient import TestClient
from pydantic import ValidationError

from agentspace.agent.tool import ToolContext
from agentspace.ai.messages import ToolCall, joined_text
from agentspace.ai.providers.fake import FakeProvider, text_reply, tool_reply
from agentspace.config import Settings
from agentspace.main import create_app
from agentspace.tools import TOOL_SETS
from agentspace.tools.todo import MAX_TODO_TEXT, MAX_TODOS, TodoParams, TodoTool
from agentspace.workspace.local import LocalWorkspace

pytestmark = pytest.mark.anyio


@pytest.fixture
def ctx(tmp_path: Path) -> ToolContext:
    return ToolContext(workspace=LocalWorkspace(tmp_path))


def params(*items: tuple[str, str]) -> TodoParams:
    """Validated arguments, as the loop builds them from the model's raw JSON."""
    return TodoParams.model_validate({"todos": [{"content": c, "status": s} for c, s in items]})


async def test_the_whole_list_comes_back_in_details_with_a_summary_for_the_model(ctx: ToolContext) -> None:
    args = params(("Read the code", "completed"), ("Write tests", "in_progress"), ("Ship", "pending"))
    out = await TodoTool().execute(args, ctx)
    assert out.details == {
        "todos": [
            {"content": "Read the code", "status": "completed"},
            {"content": "Write tests", "status": "in_progress"},
            {"content": "Ship", "status": "pending"},
        ]
    }
    assert joined_text(out.content) == (
        'Todo list updated: 1/3 completed, 1 in progress, 1 pending. In progress: "Write tests"'
    )
    assert not out.is_error


async def test_an_empty_list_clears_it(ctx: ToolContext) -> None:
    out = await TodoTool().execute(params(), ctx)
    assert out.details == {"todos": []}
    assert joined_text(out.content) == "Todo list cleared"


async def test_cancelled_items_are_counted(ctx: ToolContext) -> None:
    out = await TodoTool().execute(params(("A", "completed"), ("B", "cancelled")), ctx)
    assert joined_text(out.content) == "Todo list updated: 1/2 completed, 1 cancelled"


def test_text_is_trimmed() -> None:
    assert params(("  Write tests \n", "pending")).todos[0].content == "Write tests"


@pytest.mark.parametrize(
    "todos",
    [
        [{"content": f"Task {i}", "status": "pending"} for i in range(MAX_TODOS + 1)],
        [{"content": "x" * (MAX_TODO_TEXT + 1), "status": "pending"}],
        [{"content": "   ", "status": "pending"}],
        [{"content": "Ship", "status": "done"}],
        [{"content": "Ship"}],
    ],
    ids=["too_many", "too_long", "blank", "unknown_status", "missing_status"],
)
def test_bad_lists_are_refused(todos: list[dict]) -> None:
    with pytest.raises(ValidationError):
        TodoParams.model_validate({"todos": todos})


def test_the_limits_themselves_are_allowed() -> None:
    items = [("x" * MAX_TODO_TEXT, "pending")] * MAX_TODOS
    assert len(params(*items).todos) == MAX_TODOS


def test_it_never_asks_and_every_preset_has_it() -> None:
    assert TodoTool.needs_approval is False
    assert all("todo" in names for names in TOOL_SETS.values())


@pytest.fixture
def fake() -> FakeProvider:
    return FakeProvider([])


@pytest.fixture
def client(tmp_path: Path, fake: FakeProvider) -> Iterator[TestClient]:
    # A short approval wait: if `todo` ever asked, its call would be denied in a second instead of hanging the test.
    app = create_app(Settings(_env_file=None, data_dir=tmp_path, approval_timeout_seconds=1))
    use_fakes(app, provider=fake)
    with TestClient(app) as client:
        yield client


def test_a_run_saves_the_list_in_the_transcript_without_asking(client: TestClient, fake: FakeProvider) -> None:
    todos = [{"content": "Plan", "status": "in_progress"}]
    fake.replies = [tool_reply(ToolCall(id="t1", name="todo", arguments={"todos": todos})), text_reply("On it.")]
    # A read-only session gets it too: it changes nothing outside the conversation.
    session_id = client.post("/sessions", json={"tool_set": "read_only"}).json()["id"]
    client.post(f"/sessions/{session_id}/messages", json={"content": "Big job"})

    # A reload (or another server) reads the list back from the saved transcript (ADR-042).
    saved = client.get(f"/sessions/{session_id}").json()["messages"]
    result = next(m for m in saved if m["role"] == "tool_result")
    assert result["tool_name"] == "todo" and result["is_error"] is False
    assert result["details"] == {"todos": todos}


def test_a_refused_list_reaches_the_model_as_an_error(client: TestClient, fake: FakeProvider) -> None:
    too_many = [{"content": f"Task {i}", "status": "pending"} for i in range(MAX_TODOS + 1)]
    fake.replies = [tool_reply(ToolCall(id="t1", name="todo", arguments={"todos": too_many})), text_reply("Oops.")]
    session_id = client.post("/sessions", json={}).json()["id"]
    client.post(f"/sessions/{session_id}/messages", json={"content": "Big job"})

    result = next(m for m in client.get(f"/sessions/{session_id}").json()["messages"] if m["role"] == "tool_result")
    assert result["is_error"] is True
    assert "Invalid arguments for todo" in result["content"][0]["text"]
