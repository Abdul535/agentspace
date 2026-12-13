"""Tool search (ADR-048): big MCP tool sets wait behind `tool_search` and stay loaded for the session once found."""

from pathlib import Path
from typing import Any

import pytest
from pydantic import BaseModel, ConfigDict, ValidationError
from test_mcp import fake_config
from test_run_recipe import PromptRun, Recipe

from agentspace.agent.events import AgentEvent, MessageEndEvent, ToolApprovalRequestEvent
from agentspace.agent.hooks import LoopConfig
from agentspace.agent.loop import run_agent
from agentspace.agent.messages import AgentMessage, CompactionSummaryMessage
from agentspace.agent.tool import Tool, ToolContext, ToolResult
from agentspace.agent.tool_search import TOOL_SEARCH, ToolOffer, ToolSearchParams, rank
from agentspace.ai.messages import TextContent, ToolCall, ToolResultMessage, UserMessage, joined_text
from agentspace.ai.provider import ToolSpec
from agentspace.ai.providers.fake import FakeProvider, text_reply, tool_reply
from agentspace.tools import TOOL_SETS, build_tools
from agentspace.workspace.local import LocalWorkspace

pytestmark = pytest.mark.anyio


class OpenArgs(BaseModel):
    """Any arguments, as an MCP tool takes them."""

    model_config = ConfigDict(extra="allow")


class ServerTool(Tool[OpenArgs]):
    """A stand-in for an MCP tool: it has a `source`, so it can be deferred, and it records its calls."""

    params = OpenArgs

    def __init__(self, name: str, description: str, source: str = "github") -> None:
        self.name = f"mcp__{source}__{name}"
        self.description = description
        self.snippet = f"[{source}] {description}"
        self.source = source
        self.calls: list[dict[str, Any]] = []
        self.spec_override: dict[str, Any] | None = None

    def spec(self) -> ToolSpec:
        """Its own schema when a test sets one, as an MCP tool sends its server's."""
        spec = super().spec()
        if self.spec_override is not None:
            spec.parameters = self.spec_override
        return spec

    async def execute(self, args: OpenArgs, ctx: ToolContext) -> ToolResult:
        """Record the call and answer with the tool's name."""
        self.calls.append(args.model_dump())
        return ToolResult.text(f"ran {self.name}")


def server_tools() -> list[ServerTool]:
    """A small GitHub-like server."""
    return [
        ServerTool("create_issue", "Create a new issue in a repository."),
        ServerTool("list_pull_requests", "List pull requests of a repository, newest first."),
        ServerTool("search_code", "Search code across repositories."),
        ServerTool("get_file_contents", "Read a file from a repository at a branch."),
    ]


def offer(tools: list[Tool], history: list[AgentMessage] | None = None, threshold: int = 0) -> ToolOffer:
    """The run's offer over the built-in coding tools plus `tools`."""
    builtins: list[Tool] = build_tools(TOOL_SETS["coding"], bash=True)
    return ToolOffer([*builtins, *tools], history=history or [], threshold_tokens=threshold)


def names(tools: list[Tool]) -> list[str]:
    return [t.name for t in tools]


def search_result(*loaded: str, call_id: str = "s1") -> ToolResultMessage:
    """A saved `tool_search` result that loaded these tools, as an earlier run left it."""
    return ToolResultMessage(
        tool_call_id=call_id, tool_name=TOOL_SEARCH, content=[TextContent(text="Loaded")], details={"loaded": [*loaded]}
    )


async def drive(provider: FakeProvider, tool_offer: ToolOffer, tmp_path: Path) -> list[AgentEvent]:
    """One run of the loop with the offer wired in, as the run recipe does."""
    return [
        event
        async for event in run_agent(
            provider=provider,
            model="m",
            system_prompt="sys",
            tools=tool_offer.tools,
            history=[],
            prompt=UserMessage(content="go"),
            ctx=ToolContext(workspace=LocalWorkspace(tmp_path)),
            max_turns=10,
            config=LoopConfig(get_tools=tool_offer.offered, before_tool_call=tool_offer.before_tool_call),
        )
    ]


def results(events: list[AgentEvent]) -> list[ToolResultMessage]:
    """The tool results the run finished, in order."""
    return [e.message for e in events if isinstance(e, MessageEndEvent) and isinstance(e.message, ToolResultMessage)]


def search(query: str, call_id: str = "s1", **extra: object) -> ToolCall:
    return ToolCall(id=call_id, name=TOOL_SEARCH, arguments={"query": query, **extra})


# --- ranking ----------------------------------------------------------------------------------------------------------


def test_a_name_match_beats_a_description_mention() -> None:
    tools = server_tools()
    # "issue" is in create_issue's name; "repository" is in almost every description.
    assert rank("issue", tools, 5)[0] == "mcp__github__create_issue"
    assert rank("pull requests", tools, 1) == ["mcp__github__list_pull_requests"]


def test_an_exact_name_ranks_first_and_plural_or_case_does_not_matter() -> None:
    tools = server_tools()
    assert rank("mcp__github__search_code", tools, 5)[0] == "mcp__github__search_code"
    assert rank("search_code", tools, 5)[0] == "mcp__github__search_code"
    assert rank("ISSUES", tools, 5)[0] == "mcp__github__create_issue"


def test_no_match_and_stop_words_find_nothing() -> None:
    tools = server_tools()
    assert rank("weather forecast", tools, 5) == []
    assert rank("the of and", tools, 5) == []
    assert rank("issue", [], 5) == []


def test_the_search_reads_parameter_names_and_descriptions() -> None:
    tool = ServerTool("do_thing", "Does a thing.")
    tool.spec_override = {"type": "object", "properties": {"milestone": {"description": "Target sprint"}}}
    assert rank("sprint", [tool, *server_tools()], 5) == ["mcp__github__do_thing"]


# --- deciding what to defer -------------------------------------------------------------------------------------------


def test_below_the_threshold_every_tool_is_offered_and_there_is_no_search() -> None:
    tool_offer = offer(list(server_tools()), threshold=100_000)
    assert TOOL_SEARCH not in names(tool_offer.tools)
    assert names(tool_offer.offered()) == names(tool_offer.tools)
    assert names(tool_offer.prompt_tools) == names(tool_offer.tools)


def test_above_the_threshold_server_tools_wait_behind_tool_search() -> None:
    tool_offer = offer(list(server_tools()))
    assert names(tool_offer.offered()) == ["read", "bash", "edit", "write", "todo", TOOL_SEARCH]
    assert names(tool_offer.prompt_tools) == names(tool_offer.offered())
    # Every tool stays callable in principle, so approval rules still see them (ADR-039).
    assert "mcp__github__create_issue" in names(tool_offer.tools)
    # One fixed line says what is waiting, so the model knows to search.
    search_tool = next(t for t in tool_offer.tools if t.name == TOOL_SEARCH)
    assert "from: github (4 tools)" in search_tool.snippet


def test_built_in_tools_are_never_deferred() -> None:
    tool_offer = offer([])
    assert TOOL_SEARCH not in names(tool_offer.tools)


def test_search_arguments_are_bounded() -> None:
    with pytest.raises(ValidationError):
        ToolSearchParams.model_validate({"query": "   "})
    with pytest.raises(ValidationError):
        ToolSearchParams.model_validate({"query": "x", "limit": 0})
    with pytest.raises(ValidationError):
        ToolSearchParams.model_validate({"query": "x" * 501})
    assert ToolSearchParams.model_validate({"query": " issue "}).query == "issue"


# --- in a run ---------------------------------------------------------------------------------------------------------


async def test_a_found_tool_is_offered_from_the_next_call_and_runs(tmp_path: Path) -> None:
    tools = server_tools()
    tool_offer = offer(list(tools))
    provider = FakeProvider(
        [
            tool_reply(search("create an issue")),
            tool_reply(ToolCall(id="c2", name="mcp__github__create_issue", arguments={"title": "Bug"})),
            text_reply("done"),
        ]
    )
    events = await drive(provider, tool_offer, tmp_path)

    first, second, _ = provider.contexts
    assert "mcp__github__create_issue" not in [t.name for t in first.tools]
    # Appended after the always-loaded tools, so a load only adds to the end of the list.
    assert [t.name for t in second.tools][-1] == "mcp__github__create_issue"
    found, ran = results(events)
    assert found.details == {"loaded": ["mcp__github__create_issue"]}
    assert "mcp__github__create_issue: Create a new issue" in joined_text(found.content)
    assert not ran.is_error and tools[0].calls == [{"title": "Bug"}]


async def test_no_match_loads_nothing_and_says_what_is_waiting(tmp_path: Path) -> None:
    tool_offer = offer(list(server_tools()))
    provider = FakeProvider([tool_reply(search("weather")), text_reply("none")])
    events = await drive(provider, tool_offer, tmp_path)

    (found,) = results(events)
    assert found.details == {"loaded": []} and not found.is_error
    text = joined_text(found.content)
    assert 'No tools matched "weather"' in text and "4 tools are not loaded yet, from: github" in text
    assert [t.name for t in provider.contexts[1].tools] == [t.name for t in provider.contexts[0].tools]


async def test_calling_a_deferred_tool_without_loading_it_is_refused_with_how_to_fix_it(tmp_path: Path) -> None:
    tools = server_tools()
    tool_offer = offer(list(tools))
    provider = FakeProvider(
        [tool_reply(ToolCall(id="c1", name="mcp__github__create_issue", arguments={})), text_reply("ok")]
    )
    events = await drive(provider, tool_offer, tmp_path)

    (refused,) = results(events)
    assert refused.is_error and tools[0].calls == []
    assert 'Call tool_search with the query "mcp__github__create_issue"' in joined_text(refused.content)


async def test_a_tool_found_twice_is_loaded_once(tmp_path: Path) -> None:
    tool_offer = offer(list(server_tools()))
    provider = FakeProvider([tool_reply(search("issue", "s1"), search("create issue", "s2")), text_reply("ok")])
    events = await drive(provider, tool_offer, tmp_path)

    first, second = results(events)
    assert first.details == {"loaded": ["mcp__github__create_issue"]}
    assert "mcp__github__create_issue" not in (second.details or {})["loaded"]
    assert [t.name for t in provider.contexts[1].tools].count("mcp__github__create_issue") == 1


# --- across runs ------------------------------------------------------------------------------------------------------


def test_a_resumed_run_offers_what_earlier_runs_loaded_in_load_order() -> None:
    history: list[AgentMessage] = [
        UserMessage(content="go"),
        search_result("mcp__github__search_code", call_id="s1"),
        search_result("mcp__github__create_issue", call_id="s2"),
    ]
    tool_offer = offer(list(server_tools()), history=history)
    assert names(tool_offer.offered())[-2:] == ["mcp__github__search_code", "mcp__github__create_issue"]
    # The prompt never lists loaded tools, so loading doesn't change it.
    assert "mcp__github__search_code" not in names(tool_offer.prompt_tools)


def test_loads_before_a_compaction_still_count() -> None:
    history: list[AgentMessage] = [
        search_result("mcp__github__search_code"),
        CompactionSummaryMessage(summary="earlier work", kept=0, tokens_before=900),
        UserMessage(content="next"),
    ]
    assert "mcp__github__search_code" in names(offer(list(server_tools()), history=history).offered())


def test_failed_searches_and_malformed_details_load_nothing() -> None:
    failed = search_result("mcp__github__search_code")
    failed.is_error = True
    malformed = ToolResultMessage(
        tool_call_id="s2", tool_name=TOOL_SEARCH, content=[], details={"loaded": "mcp__github__create_issue"}
    )
    tool_offer = offer(list(server_tools()), history=[failed, malformed])
    assert names(tool_offer.offered())[-1] == TOOL_SEARCH


async def test_a_loaded_tool_whose_server_was_removed_is_dropped_and_its_call_not_found(tmp_path: Path) -> None:
    history: list[AgentMessage] = [search_result("mcp__linear__create_ticket")]
    tool_offer = offer(list(server_tools()), history=history)
    assert "mcp__linear__create_ticket" not in names(tool_offer.offered())

    provider = FakeProvider(
        [tool_reply(ToolCall(id="c1", name="mcp__linear__create_ticket", arguments={})), text_reply("ok")]
    )
    (missing,) = results(await drive(provider, tool_offer, tmp_path))
    assert missing.is_error and joined_text(missing.content) == "Tool mcp__linear__create_ticket not found."


# --- through the run recipe, with a real MCP server -------------------------------------------------------------------


async def test_a_run_defers_mcp_tools_and_a_loaded_one_still_asks_for_approval(tmp_path: Path) -> None:
    fake = FakeProvider([])
    recipe = Recipe(tmp_path, fake, tool_search_threshold_tokens=0, approval_timeout_seconds=0.05)
    recipe.mcp_servers = [fake_config()]
    fake.replies = [
        tool_reply(search("echo")),
        tool_reply(ToolCall(id="c2", name="mcp__fake__echo", arguments={"text": "hi"})),
        text_reply("ok"),
    ]
    try:
        events = await recipe.run(PromptRun(prompt=UserMessage(content="go")))
        first = fake.contexts[0]
        assert "mcp__fake__echo" not in [t.name for t in first.tools]
        assert TOOL_SEARCH in [t.name for t in first.tools]
        assert "mcp__fake__echo" not in first.system_prompt
        assert "fake (6 tools)" in first.system_prompt
        assert "mcp__fake__echo" in [t.name for t in fake.contexts[1].tools]
        # Loading doesn't change the system prompt.
        assert fake.contexts[1].system_prompt == first.system_prompt
        # A loaded MCP tool keeps its approval rule (ADR-039): it asked, nobody answered, it didn't run.
        assert any(isinstance(e, ToolApprovalRequestEvent) and e.tool_name == "mcp__fake__echo" for e in events)

        # The next run (a resume) offers it again without a search.
        fake.replies = [text_reply("again")]
        await recipe.run(PromptRun(prompt=UserMessage(content="more")))
        assert "mcp__fake__echo" in [t.name for t in fake.contexts[-1].tools]
    finally:
        await recipe.mcp.shutdown()
