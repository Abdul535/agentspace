"""The built-in tools and the named sets a session can start with."""

from collections.abc import Sequence
from typing import Literal

from agentspace.agent.tool import Tool
from agentspace.tasks.port import Background
from agentspace.tools.bash import BashTool
from agentspace.tools.edit import EditTool
from agentspace.tools.find import FindTool
from agentspace.tools.grep import GrepTool
from agentspace.tools.ls import LsTool
from agentspace.tools.read import ReadTool
from agentspace.tools.subagent import SUBAGENT
from agentspace.tools.todo import TodoTool
from agentspace.tools.web_fetch import WebFetchTool
from agentspace.tools.web_search import WebSearchTool
from agentspace.tools.write import WriteTool

# Every built-in tool class by its name, the name the model calls it by.
# TS: a dict comprehension, like Object.fromEntries(classes.map((c) => [c.name, c])).
TOOL_CLASSES: dict[str, type[Tool]] = {
    cls.name: cls
    for cls in (
        *(ReadTool, BashTool, EditTool, WriteTool, GrepTool, FindTool, LsTool, TodoTool),
        *(WebFetchTool, WebSearchTool),
    )
}

# Tools that reach the internet from our server; dropped unless the server enables them (ADR-045).
WEB_TOOLS = frozenset({"web_fetch", "web_search"})

# TS: type ToolSetName = "all" | "coding" | "read_only"
type ToolSetName = Literal["all", "coding", "read_only"]

# Presets for a new session, after pi's `createCodingTools` / `createReadOnlyTools`. A session stores the
# expanded names, so changing a preset here never changes existing sessions.
TOOL_SETS: dict[ToolSetName, tuple[str, ...]] = {
    "all": (*TOOL_CLASSES, SUBAGENT),  # TS: [...Object.keys(TOOL_CLASSES), SUBAGENT]; dicts keep insertion order
    # The web tools are in `all` only: they reach the network, so a narrower preset leaves them out (ADR-045).
    # `todo` is in every preset: it changes nothing outside the conversation (ADR-042).
    # So is `subagent`: a child gets at most its parent's tools, so a read-only parent has a read-only child (ADR-052).
    "coding": ("read", "bash", "edit", "write", "todo", SUBAGENT),
    "read_only": ("read", "grep", "find", "ls", "todo", SUBAGENT),
}


# Tools that change the workspace or run commands; a session without any of them is read-only.
WRITE_TOOLS = frozenset({"bash", "edit", "write"})


def allows_mcp(names: Sequence[str]) -> bool:
    """Whether a session with these tools gets MCP tools: not a read-only one, since an MCP tool may write (ADR-017)."""
    return not WRITE_TOOLS.isdisjoint(names)  # TS: names.some((n) => WRITE_TOOLS.has(n))


def build_tools(
    names: Sequence[str],
    *,
    bash: bool,
    web: bool = False,
    search_key: str | None = None,
    background: Background | None = None,
) -> list[Tool]:
    """Instances of the named tools, in order.

    `bash` is dropped unless enabled: the server setting overrides what a session stores,
    since the tool runs unsandboxed. The web tools likewise unless `web` (ADR-045); `web_search`
    gets the user's `search_key`. Unknown names (a tool removed since) are skipped, and so is `subagent`,
    which the run recipe adds itself since it needs the run (ADR-052). `bash` starts background commands in
    `background` (ADR-055); without it, it refuses them.
    """
    tools: list[Tool] = []
    for name in names:
        if name not in TOOL_CLASSES or (name == "bash" and not bash) or (name in WEB_TOOLS and not web):
            continue
        if name == "web_search":
            tools.append(WebSearchTool(search_key))
        elif name == "bash":
            tools.append(BashTool(background))
        else:
            tools.append(TOOL_CLASSES[name]())
    return tools
