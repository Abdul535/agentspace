"""The to-do server's prompts (ADR-109): ready-made requests the user picks in their own program, as slash commands.

A prompt only says what to do; the program's agent then does it with the server's tools, under that program's own
permissions. So none of them reads the database or carries a to-do's text.
"""

from mcp.server.mcpserver import MCPServer
from mcp.shared.exceptions import MCPError
from mcp.types import INVALID_PARAMS

MAX_PICKED = 10
"""The most to-dos `plan_my_day` picks: past this it's the whole list again, not a plan."""


def add_prompts(server: MCPServer) -> None:
    """Add the three prompts to `server`."""

    # `how_many` is text, as MCP sends every prompt argument; checked here because the SDK's own check answers a wrong
    # one with "Internal server error".
    @server.prompt(title="Plan my day")
    def plan_my_day(how_many: str = "3") -> str:
        """Pick the few open to-dos to do today, and say where to start. Optional: how many, 1 to 10 (3 if left out)."""
        # `isascii` first: `isdigit` is also true for digits such as "²", which `int` can't read.
        count = int(how_many) if how_many.isascii() and how_many.isdigit() and len(how_many) <= 2 else 0
        if not 1 <= count <= MAX_PICKED:
            raise MCPError(code=INVALID_PARAMS, message=f"how_many must be a whole number from 1 to {MAX_PICKED}.")
        return (
            f"Plan my day from my saved to-do list. Read all my open to-dos with list_todos (done: false), following "
            f"next_cursor to the end. Pick at most {count} to do today, in the order to do them, with a short reason "
            "for each and a first step for the top one. If there are fewer, use what is there; if there are none, say "
            "so. Don't change the list."
        )

    @server.prompt(title="Save what is left to do")
    def save_open_points() -> str:
        """Add what this conversation leaves undone to the to-do list, without adding anything twice."""
        return (
            "Go through our conversation and find what is still left for me to do. Read all my open to-dos with "
            "list_todos (done: false), following next_cursor to the end, and leave out what is already there. Add each "
            "of the others with add_todo, one to-do each, in words I will still understand next week. Then show me "
            "what you added. If nothing is left to do, add nothing and say so."
        )

    @server.prompt(title="Tidy my list")
    def tidy_list() -> str:
        """Find to-dos that repeat each other or are unclear, and suggest fixes. Asks before it changes anything."""
        return (
            "Help me tidy my saved to-do list. Read all my open to-dos with list_todos (done: false), following "
            "next_cursor to the end. Find the ones that say the same thing and the ones too vague to act on, and "
            "suggest for each: keep, rename (with the new title), tick off or delete. Show me the suggestions and wait "
            "for my yes before you call update_todo or delete_todo."
        )
