"""Unit tests for sofyasearch_tool_python, with the TEN runtime stubbed and
the Sofya API played by a local HTTP server."""

import asyncio
import json
import sys
import types
from contextlib import asynccontextmanager

import pytest
from aiohttp import web


class Stub:
    """Keeps its keyword arguments as attributes."""

    def __init__(self, **fields):
        self.__dict__.update(fields)


class FakeToolBase:
    """Records the tools that on_start registers with main_control."""

    def __init__(self, _name):
        self.registered = []

    def get_tool_metadata(self, _ten_env):
        return []

    async def on_start(self, ten_env):
        self.registered = [t.name for t in self.get_tool_metadata(ten_env)]

    async def on_stop(self, _ten_env):
        pass


class FakeEnv:
    def __init__(self, properties):
        self.properties = properties
        self.logs = []

    async def get_property_to_json(self, _path):
        return json.dumps(self.properties), None

    def log_debug(self, message):
        self.logs.append(message)

    def log_info(self, message):
        self.logs.append(message)

    def log_warn(self, message):
        self.logs.append(message)


runtime = types.ModuleType("ten_runtime")
runtime.Addon = object
runtime.AsyncTenEnv = object
runtime.TenEnv = object
runtime.register_addon_as_extension = lambda _name: lambda addon: addon
llm_tool = types.ModuleType("ten_ai_base.llm_tool")
llm_tool.AsyncLLMToolBaseExtension = FakeToolBase
ai_types = types.ModuleType("ten_ai_base.types")
ai_types.LLMToolMetadata = Stub
ai_types.LLMToolMetadataParameter = Stub
ai_types.LLMToolResult = dict
sys.modules.update(
    {
        "ten_runtime": runtime,
        "ten_ai_base": types.ModuleType("ten_ai_base"),
        "ten_ai_base.llm_tool": llm_tool,
        "ten_ai_base.types": ai_types,
    }
)

from ten_packages.extension.sofyasearch_tool_python import (  # noqa: E402
    extension,
)

TOOL_NAME = extension.TOOL_NAME
API_KEY = "sofya_live_test_key_0123456789"
RESULTS = [
    {
        "title": "  TEN   Framework ",
        "url": "https://example.com/ten",
        "content": "content text",
        "description": "First line.\n\n  Second\tline.",
        "published_date": "2026-11-30",
    },
    {
        "title": "No description",
        "url": "http://example.org/a?b=c",
        "content": "x" * 1500,
        "description": None,
        "published_date": None,
    },
    {"title": "Relative", "url": "/relative", "content": "dropped"},
    {"title": "Script", "url": "javascript:alert(1)", "content": "dropped"},
    {"title": "No URL", "content": "dropped"},
    "not an object",
]


def ok_body(results):
    return {
        "query": "ten framework",
        "answer": None,
        "results": results,
        "search_depth": "snippets",
        "credits_used": 1,
        "credits_remaining": 123,
    }


class FakeSofya:
    """Answers POST /v1/search with a set reply and records each request."""

    def __init__(self):
        self.status = 200
        self.body = ok_body(RESULTS)
        self.headers = {}
        self.delay = 0
        self.requests = []

    async def handle(self, request):
        self.requests.append(
            (request.headers.get("Authorization"), await request.json())
        )
        await asyncio.sleep(self.delay)
        if isinstance(self.body, str):
            return web.Response(
                status=self.status, text=self.body, headers=self.headers
            )
        return web.json_response(
            self.body, status=self.status, headers=self.headers
        )


@asynccontextmanager
async def running_tool(monkeypatch, **properties):
    """Starts the fake API and a tool that points at it."""
    sofya = FakeSofya()
    app = web.Application()
    app.router.add_post("/v1/search", sofya.handle)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = runner.addresses[0][1]
    monkeypatch.setattr(
        extension, "SOFYA_SEARCH_ENDPOINT", f"http://127.0.0.1:{port}/v1/search"
    )

    tool = extension.SofyaSearchToolExtension("sofya")
    env = FakeEnv({"api_key": API_KEY, **properties})
    await tool.on_start(env)
    try:
        yield tool, env, sofya
    finally:
        await tool.on_stop(env)
        await runner.cleanup()


async def search(tool, env, query="ten framework"):
    result = await tool.run_tool(env, TOOL_NAME, {"query": query})
    assert result["type"] == "llmresult"
    assert isinstance(result["content"], str)
    return result["content"]


@pytest.mark.asyncio
async def test_search_returns_compact_results(monkeypatch):
    async with running_tool(monkeypatch) as (tool, env, sofya):
        assert tool.registered == [TOOL_NAME]
        content = await search(tool, env, "  ten   framework ")

    assert sofya.requests == [
        (
            f"Bearer {API_KEY}",
            {
                "query": "ten framework",
                "max_results": 5,
                "search_depth": "snippets",
            },
        )
    ]
    results = json.loads(content)
    assert results == [
        {
            "title": "TEN Framework",
            "url": "https://example.com/ten",
            "snippet": "First line. Second line.",
        },
        {
            "title": "No description",
            "url": "http://example.org/a?b=c",
            "snippet": "x" * extension.MAX_SNIPPET_CHARS,
        },
    ]
    assert not any(API_KEY in line for line in env.logs)


@pytest.mark.asyncio
@pytest.mark.parametrize("configured, sent", [(0, 1), (8, 8), (50, 20)])
async def test_max_results_is_kept_in_range(monkeypatch, configured, sent):
    async with running_tool(monkeypatch, max_results=configured) as (
        tool,
        env,
        sofya,
    ):
        await search(tool, env)
    assert sofya.requests[0][1]["max_results"] == sent


@pytest.mark.asyncio
async def test_no_results(monkeypatch):
    async with running_tool(monkeypatch) as (tool, env, sofya):
        sofya.body = ok_body([])
        assert await search(tool, env) == "No Sofya search results were found."


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "status, body, headers, expected",
    [
        (
            401,
            {"detail": "Invalid API key", "error": "invalid_api_key"},
            {},
            "Sofya search failed with HTTP 401: Invalid API key",
        ),
        (
            402,
            {"detail": "Insufficient credits", "error": "no_credits"},
            {},
            "Sofya search failed with HTTP 402: Insufficient credits",
        ),
        (
            422,
            {
                "detail": [
                    {"loc": ["body", "query"], "msg": "Field required"},
                    {"loc": ["body", "max_results"], "msg": "Too large"},
                ]
            },
            {},
            "Sofya search failed with HTTP 422: Field required; Too large",
        ),
        (
            429,
            {"detail": "Too many requests", "error": "rate_limited"},
            {"Retry-After": "7"},
            "Sofya search failed with HTTP 429: Too many requests"
            " (retry after 7 s)",
        ),
        (
            502,
            "<html>Bad Gateway</html>",
            {},
            "Sofya search failed with HTTP 502",
        ),
        (200, "not json", {}, "No Sofya search results were found."),
    ],
)
async def test_error_replies_become_one_sentence(
    monkeypatch, status, body, headers, expected
):
    async with running_tool(monkeypatch) as (tool, env, sofya):
        sofya.status, sofya.body, sofya.headers = status, body, headers
        assert await search(tool, env) == expected
        # The extension still answers after a failure.
        sofya.status, sofya.body, sofya.headers = 200, ok_body(RESULTS), {}
        assert len(json.loads(await search(tool, env))) == 2


@pytest.mark.asyncio
async def test_key_in_an_error_body_is_removed(monkeypatch):
    other_key = "sofya_live_another_key_abcdef"
    async with running_tool(monkeypatch) as (tool, env, sofya):
        sofya.status = 401
        sofya.body = {"detail": f"Key {API_KEY} or {other_key} is invalid"}
        content = await search(tool, env)

    assert (
        content
        == "Sofya search failed with HTTP 401: Key *** or *** is invalid"
    )
    assert not any("sofya_live_" in line for line in env.logs)


@pytest.mark.asyncio
async def test_timeout_and_refused_connection(monkeypatch):
    monkeypatch.setattr(extension, "REQUEST_TIMEOUT_SECONDS", 0.2)
    async with running_tool(monkeypatch) as (tool, env, sofya):
        sofya.delay = 2
        assert await search(tool, env) == "Sofya search timed out."

        monkeypatch.setattr(
            extension, "SOFYA_SEARCH_ENDPOINT", "http://127.0.0.1:9/v1/search"
        )
        assert await search(tool, env) == "Sofya search could not be reached."
    assert not any(API_KEY in line for line in env.logs)


@pytest.mark.asyncio
async def test_missing_key_and_empty_query_send_nothing(monkeypatch):
    async with running_tool(monkeypatch, api_key="") as (tool, env, sofya):
        assert await search(tool, env) == (
            "Sofya search is not configured: the API key is missing."
        )
    async with running_tool(monkeypatch) as (tool, env, sofya):
        assert await search(tool, env, "   ") == "No search query was given."
        assert await tool.run_tool(env, TOOL_NAME, {}) == {
            "type": "llmresult",
            "content": "No search query was given.",
        }
        assert await tool.run_tool(env, "other", {"query": "x"}) is None
        assert sofya.requests == []


@pytest.mark.asyncio
async def test_stop_closes_the_session(monkeypatch):
    async with running_tool(monkeypatch) as (tool, env, sofya):
        session = tool.session
        assert not session.closed
        await tool.on_stop(env)
        assert session.closed and tool.session is None
        assert await search(tool, env) == "Sofya search is not running."
        assert sofya.requests == []
