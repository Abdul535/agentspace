"""The `show_file` tool (ADR-056): show the user a file from the workspace, as a card they can preview and download."""

from typing import Annotated

from pydantic import BaseModel, Field

from agentspace.agent.tool import Tool, ToolContext, ToolError, ToolResult
from agentspace.ai.messages import TextContent
from agentspace.outputs.store import MAX_FILE_BYTES, OutputLimitError, OutputStore

SHOW_FILE = "show_file"


class ShowFileParams(BaseModel):
    """Arguments of the `show_file` tool."""

    path: Annotated[str, Field(description="Path to the file to show, relative to the workspace")]


def size_label(size: int) -> str:
    """A byte count the way people read it: bytes, KB or MB."""
    if size < 1024:
        return f"{size} bytes"
    if size < 1024 * 1024:
        return f"{size / 1024:.0f} KB"
    return f"{size / 1024 / 1024:.1f} MB"


class ShowFileTool(Tool[ShowFileParams]):
    """Copies a workspace file into an output of the session, which the chat shows as a card."""

    name = SHOW_FILE
    description = (
        "Show a file from the workspace to the user: images (png, jpeg, gif, webp, svg), PDFs, HTML, CSV, "
        "Markdown and other text are previewed in the chat, any other file can be downloaded. The user sees the "
        "file as it is now; later changes don't update it, so call show_file again after changing it. "
        f"Files up to {MAX_FILE_BYTES // 1024 // 1024} MB."
    )
    params = ShowFileParams
    snippet = "Show a file (chart, image, document) to the user"
    guidelines = (
        "When you make a file the user should look at (a chart, an image, a slide deck, a report), save it in the "
        "workspace and call show_file on it, instead of pasting its contents or only naming it.",
    )

    def __init__(self, outputs: OutputStore, *, session_id: str, user_id: str) -> None:
        """Saves into `outputs` as the session `session_id` of `user_id`."""
        self.outputs = outputs
        self.session_id = session_id
        self.user_id = user_id

    async def execute(self, args: ShowFileParams, ctx: ToolContext) -> ToolResult:
        """Read the file (refused from its size when too big), save a copy, and tell the model what it showed."""
        data = await ctx.workspace.read_bytes(args.path, max_bytes=MAX_FILE_BYTES)
        try:
            block = await self.outputs.save(session_id=self.session_id, user_id=self.user_id, path=args.path, data=data)
        except OutputLimitError as exc:
            raise ToolError(f"{args.path}: {exc}") from exc
        note = f"Shown to the user: {block.name} ({block.mime_type}, {size_label(block.size)})."
        if block.preview == "none":
            note += " It can't be previewed, so the user gets a download button."
        return ToolResult(content=[TextContent(text=note), block], details={"path": args.path})
