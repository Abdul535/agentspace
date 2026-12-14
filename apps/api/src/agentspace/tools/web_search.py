"""The `web_search` tool (ADR-045): search the web with Tavily, paid with the user's own key (ADR-026).

After opencode's `tool/plugin/websearch.ts` and its Tavily provider, but one provider and a plain REST call.
The key is saved on the API keys page next to the model key, under the `tavily` name; a run reads it when it
starts. Without one, the tool still shows, and every call says where to add a key.
"""

from typing import Annotated, Any

import httpx
from pydantic import BaseModel, Field, ValidationError

from agentspace.agent.tool import Tool, ToolContext, ToolError, ToolResult

# The saved-key name and label of the search provider, on the API keys page.
TAVILY = "tavily"
TAVILY_LABEL = "Tavily"
TAVILY_URL = "https://api.tavily.com/search"
SEARCH_TIMEOUT = httpx.Timeout(20, connect=5)
# Each result's snippet as the model sees it; Tavily's are a few hundred characters.
MAX_SNIPPET_CHARS = 1000


class WebSearchParams(BaseModel):
    """Arguments of the `web_search` tool."""

    query: Annotated[str, Field(min_length=1, max_length=400, description="What to search the web for")]
    max_results: Annotated[int, Field(ge=1, le=10, description="How many results to return (default 5)")] = 5


class TavilyResult(BaseModel):
    """One result in Tavily's answer; fields we don't use are ignored."""

    title: str = ""
    url: str
    content: str = ""


class TavilyAnswer(BaseModel):
    """The part of Tavily's `/search` answer we read."""

    results: list[TavilyResult]


def error_for(status: int) -> str:
    """What to tell the model (and the user reading the tool card) for a failed Tavily answer."""
    if status in (401, 403):
        return "Tavily refused your key. Replace it in Settings → API keys."
    if status == 429:
        return "Tavily says there were too many searches just now. Wait a little, then search again."
    if status in (432, 433):
        # Tavily's own codes for a plan's or a pay-as-you-go limit being reached.
        return "Your Tavily account reached its search limit. Raise it at tavily.com, then search again."
    if status >= 500:
        return f"Tavily had a problem ({status}). Try again in a moment."
    return f"Tavily couldn't run this search ({status})."


# TS: class WebSearchTool extends Tool<WebSearchParams>
class WebSearchTool(Tool[WebSearchParams]):
    """Searches the web with Tavily and lists the results: title, URL and a snippet."""

    name = "web_search"
    # Only the query leaves, to the one provider the user chose, and it changes nothing: no question each time.
    needs_approval = False
    description = (
        "Search the web for current information beyond your training data. Returns up to 10 results, each with "
        "a title, URL and short snippet; use web_fetch on a URL to read the whole page."
    )
    params = WebSearchParams
    snippet = "Search the web"

    def __init__(self, api_key: str | None, *, transport: httpx.AsyncBaseTransport | None = None) -> None:
        """`api_key` is the user's saved Tavily key (None: not set); `transport` is a fake network in tests."""
        self.api_key = api_key
        self.transport = transport

    async def execute(self, args: WebSearchParams, ctx: ToolContext) -> ToolResult:
        """Ask Tavily; every failure is a `ToolError` saying what to do about it."""
        if not self.api_key:
            raise ToolError(
                "Web search isn't set up: add a Tavily API key in Settings → API keys (tavily.com has a free plan). "
                "Don't search again until the user says it's added."
            )
        answer = await self._search(args)
        if not answer.results:
            return ToolResult.text(f"No results for {args.query!r}.", details={"query": args.query, "results": []})
        # TS: enumerate is like results.map((r, i) => ...) with i starting at 1 here.
        blocks = [
            f"{i}. {r.title or r.url}\n{r.url}\n{r.content.strip()[:MAX_SNIPPET_CHARS]}".rstrip()
            for i, r in enumerate(answer.results[: args.max_results], start=1)
        ]
        details = {"query": args.query, "results": [{"title": r.title, "url": r.url} for r in answer.results]}
        return ToolResult.text("\n\n".join(blocks), details=details)

    async def _search(self, args: WebSearchParams) -> TavilyAnswer:
        """One `/search` call. Not retried here: a failed search costs nothing and the model can search again."""
        body: dict[str, Any] = {"query": args.query, "max_results": args.max_results, "search_depth": "basic"}
        try:
            async with httpx.AsyncClient(transport=self.transport, timeout=SEARCH_TIMEOUT) as client:
                response = await client.post(TAVILY_URL, json=body, headers={"Authorization": f"Bearer {self.api_key}"})
        except httpx.TimeoutException as exc:
            raise ToolError("Tavily took too long to answer. Try again in a moment.") from exc
        except httpx.HTTPError as exc:
            raise ToolError(f"Couldn't reach Tavily: {exc or type(exc).__name__}.") from exc
        if not response.is_success:
            raise ToolError(error_for(response.status_code))
        try:
            return TavilyAnswer.model_validate_json(response.content)
        except ValidationError as exc:
            raise ToolError("Tavily sent an unexpected answer. Try again in a moment.") from exc
