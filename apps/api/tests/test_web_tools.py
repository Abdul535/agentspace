"""The web tools (ADR-045): `web_fetch` reads a page as Markdown behind the address guard, `web_search` asks Tavily."""

import asyncio
import gzip
import json
import zlib
from pathlib import Path

import httpx
import pytest
from test_egress import FakeDns

from agentspace.agent.tool import ToolContext, ToolError
from agentspace.ai.messages import joined_text
from agentspace.mcp.egress import GuardedTransport
from agentspace.tools import TOOL_SETS, build_tools
from agentspace.tools.html_markdown import html_to_markdown
from agentspace.tools.web_fetch import MAX_DOWNLOAD_BYTES, MAX_SHOWN_BYTES, WebFetchParams, WebFetchTool
from agentspace.tools.web_search import TAVILY_URL, WebSearchParams, WebSearchTool
from agentspace.workspace.local import LocalWorkspace

pytestmark = pytest.mark.anyio

PUBLIC = "93.184.215.14"
PAGE = (
    "<html><head><title>Hi</title><script>alert(1)</script></head>"
    "<body><h1>Hello</h1><p>A <a href='/x'>link</a>.</p></body></html>"
)


@pytest.fixture
def ctx(tmp_path: Path) -> ToolContext:
    return ToolContext(workspace=LocalWorkspace(tmp_path))


def site(handler: httpx.MockTransport, dns: FakeDns | None = None) -> WebFetchTool:
    """A fetch tool whose network is `handler`, behind the real guard, with every name public unless `dns` says not."""
    resolve = dns or FakeDns({"example.com": [[PUBLIC]], "other.example": [[PUBLIC]]})
    return WebFetchTool(lambda: GuardedTransport(handler, resolve=resolve))


def answer(*responses: httpx.Response) -> tuple[httpx.MockTransport, list[httpx.Request]]:
    """A network that gives these responses in turn, and the requests it saw."""
    seen: list[httpx.Request] = []
    queue = list(responses)

    def handle(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return streamed(queue.pop(0) if len(queue) > 1 else queue[0])

    return httpx.MockTransport(handle), seen


def zipped(body: bytes, **headers: str) -> httpx.MockTransport:
    """A network that answers with `body` as sent on the wire: httpx must not unzip it before the tool reads it."""

    def handle(request: httpx.Request) -> httpx.Response:
        async def wire():
            yield body

        return httpx.Response(200, headers=headers, content=wire())

    return httpx.MockTransport(handle)


def streamed(response: httpx.Response) -> httpx.Response:
    """A fresh copy whose body arrives as a stream, as from the real network (a bytes body is read up front)."""

    async def body():
        yield response.content

    return httpx.Response(response.status_code, headers=response.headers, content=body())


def html(body: str, status: int = 200, **headers: str) -> httpx.Response:
    content_type = {"content-type": "text/html; charset=utf-8"}
    return httpx.Response(status, content=body.encode(), headers={**content_type, **headers})


async def fetch(tool: WebFetchTool, url: str, ctx: ToolContext) -> str:
    return joined_text((await tool.execute(WebFetchParams(url=url), ctx)).content)


# --- HTML to Markdown ---


def test_html_becomes_markdown_without_scripts_or_styles() -> None:
    md = html_to_markdown(PAGE, base_url="https://example.com/a/")
    assert "# Hello" in md
    assert "[link](https://example.com/x)" in md
    assert "alert" not in md


def test_empty_and_broken_html_do_not_raise() -> None:
    assert html_to_markdown("", base_url="https://example.com/").strip() == ""
    assert "text" in html_to_markdown("<div><p>text<b>unclosed", base_url="https://example.com/")


# --- web_fetch: happy path ---


async def test_a_page_comes_back_as_markdown_with_its_details(ctx: ToolContext) -> None:
    network, seen = answer(html(PAGE))
    out = await site(network).execute(WebFetchParams(url="https://example.com/page#part"), ctx)
    text = joined_text(out.content)
    assert "# Hello" in text
    assert out.details is not None
    assert out.details["url"] == "https://example.com/page"
    assert out.details["status"] == 200
    assert out.details["content_type"] == "text/html"
    assert out.details["title"] == "Hi"
    # The fragment is never sent, and the request went to the address that was checked.
    assert seen[0].url.host == PUBLIC
    assert seen[0].headers["host"] == "example.com"


async def test_plain_text_and_json_come_back_as_they_are(ctx: ToolContext) -> None:
    network, _ = answer(httpx.Response(200, json={"a": 1}))
    assert json.loads(await fetch(site(network), "https://example.com/api", ctx)) == {"a": 1}


async def test_a_redirect_is_followed_and_reported(ctx: ToolContext) -> None:
    network, seen = answer(httpx.Response(301, headers={"location": "https://other.example/new"}), html(PAGE))
    out = await site(network).execute(WebFetchParams(url="https://example.com/old"), ctx)
    assert out.details is not None and out.details["final_url"] == "https://other.example/new"
    assert len(seen) == 2


async def test_a_long_page_is_cut_and_saved_whole_in_the_workspace(ctx: ToolContext, tmp_path: Path) -> None:
    body = "<p>" + "word " * (MAX_SHOWN_BYTES // 2) + "</p>"
    network, _ = answer(html(body))
    out = await site(network).execute(WebFetchParams(url="https://example.com/long"), ctx)
    text = joined_text(out.content)
    assert out.details is not None
    saved = out.details["saved_as"]
    assert saved.startswith(".agentspace/web/") and saved in text
    assert len(text.encode()) < MAX_SHOWN_BYTES + 1024
    assert (tmp_path / saved).read_text().count("word") == MAX_SHOWN_BYTES // 2


# --- web_fetch: sad paths ---


@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1/",
        "http://10.0.0.5/admin",
        "http://169.254.169.254/latest/meta-data/",
        "http://[::1]/",
        "http://192.168.1.1/",
    ],
)
async def test_private_addresses_are_refused_before_any_request(url: str, ctx: ToolContext) -> None:
    network, seen = answer(html(PAGE))
    with pytest.raises(ToolError, match="private address"):
        await fetch(site(network), url, ctx)
    assert seen == []


async def test_a_name_that_resolves_to_a_private_address_is_refused(ctx: ToolContext) -> None:
    network, seen = answer(html(PAGE))
    with pytest.raises(ToolError, match="private address"):
        await fetch(site(network, FakeDns({"internal.example": [["10.1.2.3"]]})), "https://internal.example/", ctx)
    assert seen == []


async def test_a_redirect_to_localhost_is_refused(ctx: ToolContext) -> None:
    network, seen = answer(httpx.Response(302, headers={"location": "http://127.0.0.1:8000/admin"}))
    with pytest.raises(ToolError, match="private address"):
        await fetch(site(network), "https://example.com/", ctx)
    assert len(seen) == 1


async def test_dns_rebinding_on_the_redirect_hop_is_refused(ctx: ToolContext) -> None:
    # The same name answers public the first time and private the second: the second hop is checked again.
    dns = FakeDns({"example.com": [[PUBLIC], ["127.0.0.1"]]})
    network, seen = answer(httpx.Response(302, headers={"location": "/again"}))
    with pytest.raises(ToolError, match="private address"):
        await fetch(site(network, dns), "https://example.com/", ctx)
    assert len(seen) == 1


@pytest.mark.parametrize(
    "url", ["file:///etc/passwd", "ftp://example.com/x", "https://user:pw@example.com/", "not a url", ""]
)
async def test_urls_that_are_not_plain_web_addresses_are_refused(url: str, ctx: ToolContext) -> None:
    network, seen = answer(html(PAGE))
    with pytest.raises(ToolError):
        await fetch(site(network), url, ctx)
    assert seen == []


async def test_a_redirect_to_another_scheme_is_refused(ctx: ToolContext) -> None:
    network, _ = answer(httpx.Response(302, headers={"location": "file:///etc/passwd"}))
    with pytest.raises(ToolError, match="http"):
        await fetch(site(network), "https://example.com/", ctx)


async def test_endless_redirects_stop(ctx: ToolContext) -> None:
    network, seen = answer(httpx.Response(302, headers={"location": "/loop"}))
    with pytest.raises(ToolError, match="redirect"):
        await fetch(site(network), "https://example.com/", ctx)
    assert len(seen) <= 11


@pytest.mark.parametrize("status", [404, 403, 500, 503])
async def test_an_error_status_is_a_tool_error_naming_it(status: int, ctx: ToolContext) -> None:
    network, _ = answer(html("<p>nope</p>", status=status))
    with pytest.raises(ToolError, match=str(status)):
        await fetch(site(network), "https://example.com/", ctx)


@pytest.mark.parametrize("content_type", ["image/png", "application/pdf", "application/octet-stream", "video/mp4"])
async def test_binary_content_is_refused(content_type: str, ctx: ToolContext) -> None:
    network, _ = answer(httpx.Response(200, content=b"\x89PNG\x00\x01", headers={"content-type": content_type}))
    with pytest.raises(ToolError, match=content_type):
        await fetch(site(network), "https://example.com/file", ctx)


async def test_binary_bytes_without_a_content_type_are_refused(ctx: ToolContext) -> None:
    network, _ = answer(httpx.Response(200, content=b"\x00\x01\x02binary"))
    with pytest.raises(ToolError, match="binary"):
        await fetch(site(network), "https://example.com/file", ctx)


async def test_a_huge_page_is_read_only_up_to_the_limit(ctx: ToolContext) -> None:
    sent = {"bytes": 0}

    async def endless():
        # Far more than the limit; the tool must stop reading rather than hold it all.
        for _ in range(MAX_DOWNLOAD_BYTES // 65536 * 4):
            sent["bytes"] += 65536
            yield b"a" * 65536

    plain = {"content-type": "text/plain"}
    network = httpx.MockTransport(lambda request: httpx.Response(200, content=endless(), headers=plain))
    out = await site(network).execute(WebFetchParams(url="https://example.com/big"), ctx)
    assert out.details is not None and out.details["cut_at_bytes"] == MAX_DOWNLOAD_BYTES
    assert sent["bytes"] < MAX_DOWNLOAD_BYTES * 2
    assert "first" in joined_text(out.content)


async def test_a_compressed_page_is_unzipped(ctx: ToolContext) -> None:
    seen: list[httpx.Request] = []
    network = zipped(gzip.compress(PAGE.encode()), **{"content-type": "text/html", "content-encoding": "gzip"})
    tool = WebFetchTool(
        lambda: GuardedTransport(
            httpx.MockTransport(lambda r: seen.append(r) or network.handler(r)),  # ty: ignore[invalid-argument-type]
            resolve=FakeDns({"example.com": [[PUBLIC]]}),
        )
    )
    assert "# Hello" in await fetch(tool, "https://example.com/", ctx)
    # Only encodings we unzip ourselves, within the cap, are asked for.
    assert seen[0].headers["accept-encoding"] == "gzip, deflate"


async def test_a_zip_bomb_is_unzipped_only_up_to_the_limit(ctx: ToolContext, monkeypatch: pytest.MonkeyPatch) -> None:
    # 200 MB of zeros zips to ~200 KB: one network chunk would unzip to far more than the cap.
    bomb = gzip.compress(b"0" * (200 * 2**20), compresslevel=9)
    largest: list[int] = []
    real = zlib.decompressobj

    class Watched:
        """A decompressor that records the biggest piece it hands back."""

        def __init__(self, wbits: int = zlib.MAX_WBITS) -> None:
            self.inner = real(wbits)

        def decompress(self, data: bytes, max_length: int = 0) -> bytes:
            out = self.inner.decompress(data, max_length)
            largest.append(len(out))
            return out

        def __getattr__(self, name: str) -> object:
            return getattr(self.inner, name)

    monkeypatch.setattr(zlib, "decompressobj", Watched)
    network = zipped(bomb, **{"content-type": "text/plain", "content-encoding": "gzip"})
    out = await site(network).execute(WebFetchParams(url="https://example.com/bomb"), ctx)
    assert out.details is not None and out.details["cut_at_bytes"] == MAX_DOWNLOAD_BYTES
    assert max(largest) <= MAX_DOWNLOAD_BYTES + 1  # one byte over tells "full" from "more to come"


@pytest.mark.parametrize("encoding", ["br", "zstd", "compress"])
async def test_an_encoding_we_cannot_bound_is_refused(encoding: str, ctx: ToolContext) -> None:
    headers = {"content-type": "text/html", "content-encoding": encoding}
    network, _ = answer(httpx.Response(200, content=b"xx", headers=headers))
    with pytest.raises(ToolError, match=encoding):
        await fetch(site(network), "https://example.com/", ctx)


async def test_a_corrupt_compressed_body_is_a_tool_error(ctx: ToolContext) -> None:
    network = zipped(b"not gzip at all", **{"content-type": "text/html", "content-encoding": "gzip"})
    with pytest.raises(ToolError, match="compressed"):
        await fetch(site(network), "https://example.com/", ctx)


async def test_a_slow_server_times_out(ctx: ToolContext) -> None:
    async def slow(request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(5)
        return html(PAGE)

    tool = WebFetchTool(
        lambda: GuardedTransport(httpx.MockTransport(slow), resolve=FakeDns({"example.com": [[PUBLIC]]})),
        timeout_seconds=0.05,
    )
    with pytest.raises(ToolError, match="took longer"):
        await fetch(tool, "https://example.com/", ctx)


async def test_a_name_that_does_not_resolve_says_so(ctx: ToolContext) -> None:
    network, _ = answer(html(PAGE))
    with pytest.raises(ToolError, match="Couldn't reach"):
        await fetch(site(network, FakeDns({})), "https://nowhere.invalid/", ctx)


# --- web_search ---


def tavily(handler) -> WebSearchTool:
    return WebSearchTool("tvly-test-key", transport=httpx.MockTransport(handler))


async def test_search_sends_the_query_with_the_users_key_and_lists_the_results(ctx: ToolContext) -> None:
    seen: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(
            200,
            json={
                "results": [
                    {"title": "Python", "url": "https://python.org", "content": "The language."},
                    {"title": "PyPI", "url": "https://pypi.org", "content": "Packages."},
                ]
            },
        )

    out = await tavily(handle).execute(WebSearchParams(query="python", max_results=2), ctx)
    text = joined_text(out.content)
    assert "1. Python\nhttps://python.org\nThe language." in text
    assert "2. PyPI" in text
    assert str(seen[0].url) == TAVILY_URL
    assert seen[0].headers["authorization"] == "Bearer tvly-test-key"
    assert json.loads(seen[0].content)["query"] == "python"
    assert json.loads(seen[0].content)["max_results"] == 2
    assert out.details == {
        "query": "python",
        "results": [{"title": "Python", "url": "https://python.org"}, {"title": "PyPI", "url": "https://pypi.org"}],
    }


async def test_no_results_says_so(ctx: ToolContext) -> None:
    out = await tavily(lambda r: httpx.Response(200, json={"results": []})).execute(WebSearchParams(query="zzz"), ctx)
    assert "No results" in joined_text(out.content)


async def test_search_without_a_key_tells_the_user_where_to_add_one(ctx: ToolContext) -> None:
    called: list[httpx.Request] = []
    tool = WebSearchTool(None, transport=httpx.MockTransport(lambda r: called.append(r) or httpx.Response(200)))
    with pytest.raises(ToolError, match=r"Settings → API keys"):
        await tool.execute(WebSearchParams(query="x"), ctx)
    assert called == []


@pytest.mark.parametrize(
    ("status", "words"),
    [(401, "refused your key"), (403, "refused your key"), (429, "too many"), (432, "limit"), (500, "Try again")],
)
async def test_search_errors_say_what_to_do(status: int, words: str, ctx: ToolContext) -> None:
    with pytest.raises(ToolError, match=words):
        await tavily(lambda r: httpx.Response(status, json={"detail": "x"})).execute(WebSearchParams(query="x"), ctx)


async def test_a_malformed_search_answer_is_a_tool_error(ctx: ToolContext) -> None:
    with pytest.raises(ToolError, match="unexpected"):
        await tavily(lambda r: httpx.Response(200, text="<html>")).execute(WebSearchParams(query="x"), ctx)


async def test_search_down_is_a_tool_error(ctx: ToolContext) -> None:
    def down(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused")

    with pytest.raises(ToolError, match="Couldn't reach Tavily"):
        await tavily(down).execute(WebSearchParams(query="x"), ctx)


# --- switching them on ---


def test_web_tools_are_in_the_all_preset_only() -> None:
    assert {"web_fetch", "web_search"} <= set(TOOL_SETS["all"])
    assert not {"web_fetch", "web_search"} & set(TOOL_SETS["coding"] + TOOL_SETS["read_only"])


def test_web_tools_are_dropped_unless_the_server_enables_them() -> None:
    names = ["read", "web_fetch", "web_search"]
    assert [t.name for t in build_tools(names, bash=True)] == ["read"]
    assert [t.name for t in build_tools(names, bash=True, web=True)] == names


def test_fetch_asks_first_and_search_does_not() -> None:
    assert WebFetchTool.needs_approval
    assert not WebSearchTool.needs_approval
