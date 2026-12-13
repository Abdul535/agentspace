"""Tool search (ADR-048): big MCP tool sets are offered on demand, after pi's `extensions/tool-search/tool.ts`.

`ToolOffer` splits a run's tools into the ones every model call gets and the deferred ones, which wait
until the model finds them with the `tool_search` tool. A found tool is offered from the next call on,
and the result's `details.loaded` is the record a later run reads back from the transcript, so a resumed
run or one after compaction offers the same tools. `rank` is a BM25 search over names and descriptions.
"""

import json
import math
import re
import unicodedata
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Annotated, Any

from pydantic import BaseModel, Field, StringConstraints, ValidationError

from agentspace.agent.hooks import BeforeToolCallContext, BeforeToolCallResult
from agentspace.agent.messages import AgentMessage
from agentspace.agent.tool import Tool, ToolContext, ToolResult
from agentspace.ai.messages import ToolResultMessage

TOOL_SEARCH = "tool_search"
DEFAULT_LIMIT = 5
MAX_LIMIT = 20
MAX_QUERY = 500

# Fixed and naming no tools, so it never changes while servers come and go (prompt caching, ADR-048 §7).
DESCRIPTION = (
    "Search the tools that are not loaded yet (such as tools of MCP servers) and load the best matches. "
    "Loaded tools can be called from your next call on and stay available for the rest of the session. "
    "Search with words about what you want to do or the service it acts on; an exact tool name also works."
)

# --- ranking ----------------------------------------------------------------------------------------------------------

STOP_WORDS = frozenset(
    "a an and are as at be by for from in is it of on or that the this to with".split()  # TS: "...".split(" ")
)

# A query term in the name counts this many times its IDF: more than any number of mentions in the description,
# whose share is at most k1 + 1 (2.2) times it.
NAME_WEIGHT = 3
K1 = 1.2
B = 0.75


def stem(term: str) -> str:
    """A naive singular, so `issues` matches `issue` and `searches` matches `search`."""
    if len(term) > 4 and term.endswith("ies"):
        return term[:-3] + "y"
    if len(term) > 4 and re.search(r"(ches|shes|sses|xes|zes)$", term):
        return term[:-2]
    if len(term) > 3 and term.endswith("s") and not term.endswith("ss"):
        return term[:-1]
    return term


def tokenize(text: str) -> list[str]:
    """Words of `text`, split at camelCase and `_`, lowercased, without stop words, ASCII ones made singular."""
    text = unicodedata.normalize("NFC", text)
    text = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", text)
    text = re.sub(r"([A-Z]+)([A-Z][a-z])", r"\1 \2", text)
    # `\W` is "not a word character"; `_` is one in regex, so it's split on explicitly.
    words = re.split(r"[\W_]+", text.lower())
    return [stem(w) if w.isascii() else w for w in words if w and w not in STOP_WORDS]


def resolve_ref(ref: str, root: Any) -> Any:
    """The subschema a local `$ref` (`#/$defs/Name`) points at, or None."""
    if not ref.startswith("#/"):
        return None
    node = root
    for part in ref[2:].split("/"):
        if not isinstance(node, dict) or part not in node:
            return None
        node = node[part]
    return node


def schema_text(schema: Any, root: Any, parts: list[str], seen: set[int]) -> None:
    """Collect a schema's descriptions and property names, following local `$ref`s once each."""
    if not isinstance(schema, dict):
        return
    if isinstance(ref := schema.get("$ref"), str):
        target = resolve_ref(ref, root)
        # Keyed by identity: a recursive definition would otherwise be read forever.
        if isinstance(target, dict) and id(target) not in seen:
            seen.add(id(target))
            schema_text(target, root, parts, seen)
    if isinstance(description := schema.get("description"), str):
        parts.append(description)
    if isinstance(properties := schema.get("properties"), dict):
        for name, prop in properties.items():
            parts.append(str(name))
            schema_text(prop, root, parts, seen)
    schema_text(schema.get("items"), root, parts, seen)
    for key in ("anyOf", "oneOf", "allOf"):
        if isinstance(variants := schema.get(key), list):
            for variant in variants:
                schema_text(variant, root, parts, seen)


def normalize_name(name: str) -> str:
    """Lowercase, with anything but letters, digits and `_` as `_`, so `search-code` matches `search_code`."""
    return re.sub(r"[^a-z0-9_]", "_", name.strip().lower())


@dataclass(frozen=True)
class Document:
    """One tool as the ranker reads it: its name's terms and its text's term counts."""

    name: str
    name_terms: frozenset[str]
    local_terms: frozenset[str]
    """Terms of the part after the last `__` (`search_code` of `mcp__github__search_code`): what models say."""
    counts: Counter[str]
    length: int


def document(tool: Tool) -> Document:
    """The ranker's view of a tool: name terms apart from its description and schema text."""
    spec = tool.spec()
    parts = [spec.description]
    schema_text(spec.parameters, spec.parameters, parts, set())
    counts = Counter(tokenize(" ".join(parts)))
    return Document(
        name=spec.name,
        name_terms=frozenset(tokenize(spec.name)),
        local_terms=frozenset(tokenize(spec.name.split("__")[-1])),
        counts=counts,
        length=sum(counts.values()),
    )


def rank(query: str, tools: Sequence[Tool], limit: int) -> list[str]:
    """Names of the tools that best match `query`, best first, at most `limit`; none when nothing matches.

    Okapi BM25 over the description and schema text, with the name as a heavier field. A tool matching more
    of the query's terms ranks above one matching fewer; a query that is exactly a tool's name (or the part
    after its last `__`) ranks that tool first. Ties keep the tools' order.
    """
    terms = set(tokenize(query))
    if not terms or not tools or limit <= 0:
        return []
    docs = [document(tool) for tool in tools]
    average = sum(d.length for d in docs) / len(docs) or 1
    idf = {}
    for term in terms:
        frequency = sum(1 for d in docs if term in d.name_terms or term in d.counts)
        idf[term] = math.log(1 + (len(docs) - frequency + 0.5) / (frequency + 0.5))
    # A tool whose whole short name is in the query gets one more match of every term (pi's full-name bonus).
    full_name_bonus = sum(idf.values())
    exact = normalize_name(query)
    scored: list[tuple[bool, int, float, str]] = []
    for d in docs:
        norm = K1 * (1 - B + B * d.length / average)
        score, covered = 0.0, 0
        for term in terms:
            count = d.counts.get(term, 0)
            weight = (NAME_WEIGHT if term in d.name_terms else 0) + count * (K1 + 1) / (count + norm)
            if weight > 0:
                covered += 1
            score += idf[term] * weight
        if score == 0:
            continue
        if d.local_terms and d.local_terms <= terms:  # TS: `<=` on sets is "is a subset of"
            score += full_name_bonus
        name = normalize_name(d.name)
        scored.append((name == exact or name.endswith(f"__{exact}"), covered, score, d.name))
    # TS: sort is stable, also with reverse=True, so equal keys keep the tools' order.
    scored.sort(key=lambda s: (s[0], s[1], s[2]), reverse=True)
    return [name for *_, name in scored[:limit]]


# --- the run's offer --------------------------------------------------------------------------------------------------


class ToolSearchParams(BaseModel):
    """What the model sends to `tool_search`."""

    # TS: like z.string().trim().min(1).max(500); the trim happens before the length checks.
    query: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=MAX_QUERY)] = Field(
        description="Words about what you want to do or the service it acts on, or an exact tool name."
    )
    limit: int = Field(
        default=DEFAULT_LIMIT, ge=1, le=MAX_LIMIT, description=f"Most tools to load. Defaults to {DEFAULT_LIMIT}."
    )


class LoadedDetails(BaseModel):
    """`details` of a saved `tool_search` result: the tools it loaded."""

    loaded: list[str]


def loaded_in(history: Sequence[AgentMessage]) -> list[str]:
    """Tools earlier `tool_search` calls loaded, in load order, read from the whole transcript.

    The whole transcript, not what the model reads: compaction keeps every message (ADR-009), so loads
    made before a summary still count. A failed search or details of the wrong shape load nothing.
    """
    names: list[str] = []
    for message in history:
        if not isinstance(message, ToolResultMessage) or message.tool_name != TOOL_SEARCH or message.is_error:
            continue
        try:
            names.extend(LoadedDetails.model_validate(message.details or {}).loaded)
        except ValidationError:
            continue
    return list(dict.fromkeys(names))  # de-duplicated, first load first


def definition_tokens(tools: Sequence[Tool]) -> int:
    """About how many tokens the tools' definitions cost on every call: characters ÷ 4, like our other estimates."""
    return sum(len(json.dumps(tool.spec().model_dump())) for tool in tools) // 4


def plural(count: int, word: str) -> str:
    """`1 tool`, `2 tools`."""
    return f"{count} {word}{'' if count == 1 else 's'}"


class ToolOffer:
    """A run's tools, split into those every model call offers and those loaded on demand (ADR-048).

    `tools`: every tool a call may reach, deferred ones included, for the loop and the approval gate.
    `prompt_tools`: what the system prompt lists; it never changes within a session's runs when tools load.
    `offered()`: what the next model call gets. `before_tool_call` refuses calls to tools not loaded yet.
    """

    def __init__(self, tools: Sequence[Tool], *, history: Sequence[AgentMessage], threshold_tokens: int) -> None:
        """Defer the tools that have a `source` when their definitions pass `threshold_tokens`, and restore
        the ones the transcript's `tool_search` results loaded (a tool gone since is skipped)."""
        deferrable = [tool for tool in tools if tool.source is not None]
        self.deferred: dict[str, Tool] = {}
        self.loaded: list[str] = []
        if not deferrable or definition_tokens(deferrable) <= threshold_tokens:
            self.always = list(tools)
            self.tools = list(tools)
            self.prompt_tools = list(tools)
            return
        self.deferred = {tool.name: tool for tool in deferrable}
        self.loaded = [name for name in loaded_in(history) if name in self.deferred]
        self.always = [tool for tool in tools if tool.source is None]
        self.always.append(ToolSearchTool(self))
        self.tools = [*self.always, *deferrable]
        self.prompt_tools = list(self.always)

    def offered(self) -> list[Tool]:
        """The tools for the next model call: the always-offered ones, then loaded ones in load order."""
        # Loads only append, so a provider cache over the start of the tool list keeps that part.
        return [*self.always, *(self.deferred[name] for name in self.loaded)]

    def sources(self) -> str:
        """`github (31 tools), linear (12 tools)`: where the deferred tools come from."""
        counts = Counter(tool.source for tool in self.deferred.values())
        return ", ".join(f"{source} ({plural(count, 'tool')})" for source, count in counts.items())

    async def before_tool_call(self, ctx: BeforeToolCallContext) -> BeforeToolCallResult | None:
        """Refuse a call to a deferred tool the model hasn't loaded: it never saw that tool's schema."""
        name = ctx.tool_call.name
        if name not in self.deferred or name in self.loaded:
            return None
        reason = (
            f'Tool {name} is not loaded yet. Call {TOOL_SEARCH} with the query "{name}" to load it, then call it again.'
        )
        return BeforeToolCallResult(block=True, reason=reason)

    def search(self, query: str, limit: int) -> list[Tool]:
        """Find deferred tools not loaded yet and load them for the rest of the session; the loaded ones."""
        candidates = [tool for name, tool in self.deferred.items() if name not in self.loaded]
        found = rank(query, candidates, limit)
        # No await between the read above and this write, so two searches in one batch can't load a tool twice.
        self.loaded.extend(found)
        return [self.deferred[name] for name in found]

    def waiting(self) -> int:
        """How many deferred tools are not loaded yet."""
        return len(self.deferred) - len(self.loaded)


class ToolSearchTool(Tool[ToolSearchParams]):
    """`tool_search`: the model finds deferred tools and loads the matches into its run's `ToolOffer`."""

    name = TOOL_SEARCH
    description = DESCRIPTION
    params = ToolSearchParams

    def __init__(self, offer: ToolOffer) -> None:
        self.offer = offer
        # Per instance: the prompt's tool list says which servers wait, fixed for the run (ADR-048 §7).
        self.snippet = (
            f"Find and load tools that are loaded on demand, from: {offer.sources()}. Search before calling one; "
            "a loaded tool stays available for the rest of the session."
        )

    async def execute(self, args: ToolSearchParams, ctx: ToolContext) -> ToolResult:
        """Load the best matches and list them; with none, say how many tools wait and where they're from."""
        found = self.offer.search(args.query, args.limit)
        details = {"loaded": [tool.name for tool in found]}
        if not found:
            waiting = self.offer.waiting()
            if waiting == 0:
                return ToolResult.text(f'No tools matched "{args.query}": every tool is already loaded.', details)
            verb = "is" if waiting == 1 else "are"
            text = (
                f'No tools matched "{args.query}". {plural(waiting, "tool")} {verb} not loaded yet, from: '
                f"{self.offer.sources()}. Try other words, such as the service or what the tool acts on."
            )
            return ToolResult.text(text, details)
        lines = [f"- {tool.name}: {first_line(tool.description)}" for tool in found]
        header = f"Loaded {plural(len(found), 'tool')}. You can call them from your next call on:"
        return ToolResult.text("\n".join([header, *lines]), details)


def first_line(text: str) -> str:
    """The first line of a description, at most 200 characters."""
    stripped = text.strip()
    return stripped.splitlines()[0][:200] if stripped else ""
