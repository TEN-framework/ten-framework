# sofyasearch_tool_python

Gives a TEN agent a `sofya_search` tool that searches the web with the
[Sofya](https://sofya.co) search API. The LLM calls the tool with a query and gets back a
short list of results to answer from.

## Configuration

| Property | Default | Description |
| --- | --- | --- |
| `api_key` | `${env:SOFYA_API_KEY}` | Sofya API key. Keys start with `sofya_live_`. |
| `max_results` | `5` | Results returned per search, from 1 to 20. |

Create a key in the [Sofya dashboard](https://sofya.co/dashboard) and set `SOFYA_API_KEY`
in `ai_agents/.env`.

## Usage

Add the node to a graph and connect its `tool_register` command to `main_control`, as with
any tool extension:

```json
{
  "type": "extension",
  "name": "sofyasearch_tool_python",
  "addon": "sofyasearch_tool_python",
  "extension_group": "default",
  "property": {
    "api_key": "${env:SOFYA_API_KEY|}"
  }
}
```

## Tool

`sofya_search` takes one argument, `query`. Each search is one request:

```bash
curl -s https://sofya.co/v1/search \
  -H "Authorization: Bearer $SOFYA_API_KEY" \
  -H "Content-Type: application/json" \
  -d '{"query": "hello world", "max_results": 5, "search_depth": "snippets"}'
```

The tool result is a JSON list with one object per result:

```json
[
  {
    "title": "Hello World Introduction",
    "url": "https://example.com/hello-world",
    "snippet": "A short text from the page."
  }
]
```

Snippets have their whitespace collapsed and are cut to 500 characters. Results without an
absolute `http` or `https` URL are left out.

If a search fails, the tool result is one sentence that says why, such as
`Sofya search failed with HTTP 401: Invalid API key`, and the agent keeps running. This
covers a missing or invalid key, no credits left, a rate limit, a timeout (15 seconds) and
server errors. The API key is never logged or returned.

## Tests

```bash
task test-extension EXTENSION=agents/ten_packages/extension/sofyasearch_tool_python
```

The tests stub the TEN runtime and run the extension against a local HTTP server.

## Misc

See the [Sofya API documentation](https://sofya.co/docs).
