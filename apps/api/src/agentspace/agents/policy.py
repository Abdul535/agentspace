"""What a custom agent may do in a run (ADR-059 §3): the one place its allow-lists are applied.

The worker builds an `AgentPolicy` from the chat's agent and the user's MCP servers; the run recipe then asks it for
the preamble, the session's tools, the skills, the servers, the final tool list and the error for a refused call.
Tools the agent doesn't allow are never built, so the model never sees them and nothing can run them.
"""

from collections.abc import Sequence
from dataclasses import dataclass

from agentspace.agent.hooks import BeforeToolCallResult
from agentspace.agent.skills import Skill
from agentspace.agent.tool import Tool
from agentspace.agent.tool_search import TOOL_SEARCH
from agentspace.agents.models import AgentRow
from agentspace.mcp.manager import ServerConfig
from agentspace.memory.tool import MEMORY
from agentspace.session.models import SessionRow
from agentspace.tools import TOOL_CLASSES
from agentspace.tools.bash import BASH
from agentspace.tools.show_file import SHOW_FILE
from agentspace.tools.subagent import SUBAGENT
from agentspace.tools.task import TASK

GRANTABLE_TOOLS: tuple[str, ...] = (*TOOL_CLASSES, SUBAGENT, SHOW_FILE, MEMORY)
"""Every tool an agent can be given, in the order the form lists them. `memory` also stands for reading memories:
an agent without it neither sees nor saves any (ADR-065 §4)."""

# Helpers that come with what they serve and are never listed: `task` checks on background bash or subagents
# (ADR-055), `tool_search` loads MCP tools (ADR-048).
TASK_SERVES = frozenset({BASH, SUBAGENT})

REFUSED = "not_allowed"
"""`details.refused` on the error result of a call the agent isn't allowed, so the UI can mark it."""


@dataclass(frozen=True)
class AgentPolicy:
    """One agent's instructions and allow-lists, as one run applies them."""

    agent_id: str
    name: str
    instructions: str
    tools: tuple[str, ...]
    """Allowed grantable tools, in the agent's order."""
    skills: frozenset[str]
    servers: tuple[ServerConfig, ...]
    """The user's enabled MCP servers this agent may use."""

    @classmethod
    def of(cls, agent: AgentRow, servers: Sequence[ServerConfig]) -> "AgentPolicy":
        """The policy of `agent`, given the user's enabled MCP `servers` (it keeps the ones the agent may use)."""
        granted = set(agent.mcp_servers)
        return cls(
            agent_id=agent.id,
            name=agent.name,
            instructions=agent.instructions,
            tools=tuple(name for name in agent.tools if name in GRANTABLE_TOOLS),
            skills=frozenset(agent.skills),
            servers=tuple(server for server in servers if server.id in granted),
        )

    def session(self, session: SessionRow) -> SessionRow:
        """The session as this agent runs it: its instructions, and only the tools both the session and agent allow.

        A copy, never saved. A top-level agent chat stores every tool, so it gets the agent's list (an edit that adds
        one applies on the next run); a subagent's child stores its subset and keeps its stored prompt, which is the
        agent's instructions plus the subagent note (ADR-052).
        """
        child = session.parent_session_id is not None
        # TS: `{ ...session, ...changes }` as a new, detached row; `model_copy` would share the database row's state.
        return SessionRow.model_validate(
            session.model_dump()
            | {
                "system_prompt": session.system_prompt if child else self.instructions,
                "tools": [name for name in self.tools if name in session.tools],
            }
        )

    @property
    def allows_mcp(self) -> bool:
        """Whether the run connects MCP servers: when the agent was granted any, write tools or not (ADR-059 §3)."""
        return bool(self.servers)

    @property
    def allows_memory(self) -> bool:
        """Whether the run reads and writes long-term memory: only when the agent was granted `memory` (ADR-065)."""
        return MEMORY in self.tools

    def skills_for(self, skills: Sequence[Skill]) -> list[Skill]:
        """The loaded skills this agent may read; the others are neither listed nor readable (ADR-016 §4)."""
        return [skill for skill in skills if skill.name in self.skills]

    def allows(self, tool: Tool) -> bool:
        """Whether a built tool may stay in the run: granted, a granted tool's helper, or a granted server's."""
        if tool.source is not None:
            return tool.source in {server.name for server in self.servers}
        if tool.name == TASK:
            return not TASK_SERVES.isdisjoint(self.tools)
        if tool.name == TOOL_SEARCH:
            return self.allows_mcp
        return tool.name in self.tools

    def filter(self, tools: Sequence[Tool]) -> list[Tool]:
        """The run's tools this agent allows, in order; the last step before anything is offered to the model."""
        return [tool for tool in tools if self.allows(tool)]

    def refuse(self, name: str) -> BeforeToolCallResult:
        """The error a call to a tool the run doesn't have gets: which agent refused it and what it can use."""
        listed = ", ".join(self.tools) or "none"
        return BeforeToolCallResult(
            block=True,
            reason=f"This agent ({self.name}) can't use {name}. Its tools are: {listed}. Do the task with those, "
            "or tell the user which tool you would need.",
            details={"refused": REFUSED, "agent": self.name},
        )
