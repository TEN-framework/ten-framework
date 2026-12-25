#
# This file is part of TEN Framework, an open source project.
# Licensed under the Apache License, Version 2.0.
# See the LICENSE file for more information.
#
import asyncio
import json
import re
from urllib.parse import urlsplit

import aiohttp
from pydantic import BaseModel
from ten_ai_base.llm_tool import AsyncLLMToolBaseExtension
from ten_ai_base.types import (
    LLMToolMetadata,
    LLMToolMetadataParameter,
    LLMToolResult,
)
from ten_runtime import AsyncTenEnv

TOOL_NAME = "sofya_search"
TOOL_DESCRIPTION = "Use Sofya to search the web for latest information. Call this function if you are not sure about the answer."

SOFYA_SEARCH_ENDPOINT = "https://sofya.co/v1/search"
REQUEST_TIMEOUT_SECONDS = 15
MAX_RESULTS_LIMIT = 20
MAX_SNIPPET_CHARS = 500
MAX_ERROR_CHARS = 200

API_KEY_PATTERN = re.compile(r"sofya_live_[A-Za-z0-9_-]+")


class SofyaSearchToolConfig(BaseModel):
    api_key: str = ""
    max_results: int = 5


def _clean(value) -> str:
    """Returns a string with every run of whitespace turned into one space."""
    return " ".join(value.split()) if isinstance(value, str) else ""


def _is_web_url(url) -> bool:
    if not isinstance(url, str):
        return False
    try:
        parts = urlsplit(url)
    except ValueError:
        return False
    return parts.scheme in ("http", "https") and bool(parts.netloc)


class SofyaSearchToolExtension(AsyncLLMToolBaseExtension):

    def __init__(self, name: str) -> None:
        super().__init__(name)
        self.config = SofyaSearchToolConfig()
        self.session: aiohttp.ClientSession | None = None

    async def on_start(self, ten_env: AsyncTenEnv) -> None:
        config_json, _ = await ten_env.get_property_to_json("")
        self.config = SofyaSearchToolConfig.model_validate_json(config_json)
        if not self.config.api_key:
            ten_env.log_warn("Sofya api_key is not set, searches will fail")
        self.session = aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=REQUEST_TIMEOUT_SECONDS)
        )
        await super().on_start(ten_env)

    async def on_stop(self, ten_env: AsyncTenEnv) -> None:
        if self.session and not self.session.closed:
            await self.session.close()
        self.session = None
        await super().on_stop(ten_env)

    def get_tool_metadata(self, ten_env: AsyncTenEnv) -> list[LLMToolMetadata]:
        ten_env.log_debug("get_tool_metadata")
        return [
            LLMToolMetadata(
                name=TOOL_NAME,
                description=TOOL_DESCRIPTION,
                parameters=[
                    LLMToolMetadataParameter(
                        name="query",
                        type="string",
                        description="The search query to call Sofya Search.",
                        required=True,
                    ),
                ],
            )
        ]

    async def run_tool(
        self, ten_env: AsyncTenEnv, name: str, args: dict
    ) -> LLMToolResult | None:
        if name != TOOL_NAME:
            return None
        query = _clean(args.get("query"))
        if not query:
            content = "No search query was given."
        else:
            content = await self._search(ten_env, query)
        return {"type": "llmresult", "content": content}

    async def _search(self, ten_env: AsyncTenEnv, query: str) -> str:
        """Returns the text handed to the LLM: results as JSON, or the reason
        there are none. It never raises and never includes the API key."""
        if not self.config.api_key:
            return "Sofya search is not configured: the API key is missing."
        if self.session is None or self.session.closed:
            return "Sofya search is not running."

        headers = {"Authorization": "Bearer " + self.config.api_key}
        payload = {
            "query": query,
            "max_results": min(
                max(self.config.max_results, 1), MAX_RESULTS_LIMIT
            ),
            "search_depth": "snippets",
        }
        try:
            async with self.session.post(
                SOFYA_SEARCH_ENDPOINT, headers=headers, json=payload
            ) as response:
                status = response.status
                retry_after = response.headers.get("Retry-After", "")
                body = await response.text()
        except asyncio.TimeoutError:
            ten_env.log_warn("Sofya search timed out")
            return "Sofya search timed out."
        except aiohttp.ClientError as e:
            ten_env.log_warn(f"Sofya search request failed: {self._redact(e)}")
            return "Sofya search could not be reached."

        try:
            data = json.loads(body)
        except ValueError:
            data = None

        if status != 200:
            message = f"Sofya search failed with HTTP {status}"
            detail = self._error_detail(data)
            if detail:
                message += f": {detail}"
            if retry_after:
                message += f" (retry after {_clean(retry_after)[:20]} s)"
            ten_env.log_warn(message)
            return message

        results = self._compact_results(data)
        ten_env.log_info(f"Sofya search returned {len(results)} results")
        if not results:
            return "No Sofya search results were found."
        return json.dumps(results, ensure_ascii=False)

    def _redact(self, value) -> str:
        text = str(value)
        if self.config.api_key:
            text = text.replace(self.config.api_key, "***")
        return API_KEY_PATTERN.sub("***", text)

    def _error_detail(self, data) -> str:
        """Reads `detail` from an error body. A 422 carries a list of issues."""
        detail = data.get("detail") if isinstance(data, dict) else None
        if isinstance(detail, list):
            detail = "; ".join(
                _clean(item.get("msg"))
                for item in detail
                if isinstance(item, dict)
            )
        return self._redact(_clean(detail))[:MAX_ERROR_CHARS]

    def _compact_results(self, data) -> list[dict]:
        """Keeps the title, URL and snippet of each result that has a web URL."""
        items = data.get("results") if isinstance(data, dict) else None
        results = []
        for item in items if isinstance(items, list) else []:
            if not isinstance(item, dict) or not _is_web_url(item.get("url")):
                continue
            snippet = _clean(item.get("description")) or _clean(
                item.get("content")
            )
            results.append(
                {
                    "title": _clean(item.get("title")),
                    "url": item["url"],
                    "snippet": snippet[:MAX_SNIPPET_CHARS].rstrip(),
                }
            )
        return results
