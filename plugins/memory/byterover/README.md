# ByteRover Memory Provider

Persistent memory via the `brv` CLI — hierarchical knowledge tree with tiered retrieval (fuzzy text → LLM-driven search).

## Requirements

Install the ByteRover CLI:
```bash
curl -fsSL https://byterover.dev/install.sh | sh
# or
npm install -g byterover-cli
```

## Setup

```bash
hermes memory setup    # select "byterover"
```

Or manually:
```bash
hermes config set memory.provider byterover
# Optional cloud sync:
echo "BRV_API_KEY=your-key" >> ~/.hermes/.env
```

## Config

| Env Var | Required | Description |
|---------|----------|-------------|
| `BRV_API_KEY` | No | Cloud sync key (optional, local-first by default) |
| `BRV_REWRITE_MCP_COMMAND` | No | Optional local query rewrite MCP command |
| `BRV_REWRITE_MCP_ARGS_JSON` | No | JSON array of extra stdio args, for example `["-m", "memory_rewrite_mcp.mcp_server"]` |
| `BRV_REWRITE_MCP_ARGS` | No | Shell-style fallback for stdio args when JSON is inconvenient |
| `BRV_REWRITE_MCP_PYTHONPATH` | No | Prepended to the MCP subprocess `PYTHONPATH` |
| `BRV_REWRITE_MCP_ENV_JSON` | No | JSON object of extra environment variables for the MCP subprocess |
| `BRV_REWRITE_MCP_TOOL` | No | MCP tool name to call, defaults to `rewrite_query` |
| `BRV_REWRITE_URL` | No | Optional local query rewrite service URL used as a legacy fallback |
| `BRV_REWRITE_TIMEOUT_MS` | No | Rewrite request timeout in milliseconds, defaults to `1500` |
| `BRV_PREFETCH_TOTAL_TIMEOUT_MS` | No | Total prefetch budget in milliseconds, defaults to `6000` |
| `BRV_REWRITE_MAX_CANDIDATES` | No | Max rewritten search queries to try, defaults to `3` |
| `BRV_REWRITE_MAX_KEYWORDS` | No | Passed through to the rewrite service, defaults to `8` |
| `BRV_REWRITE_LANGUAGE_HINT` | No | Optional language hint, defaults to `auto` |

Working directory: `$HERMES_HOME/byterover/` (profile-scoped).

## Optional External Query Rewrite Service

Hermes does not ship a built-in query rewrite service for ByteRover. If you want better recall for natural-language prompts, you can run a local rewrite service outside the Hermes repository and point the plugin at it.

This external component is intentionally out of tree:
- It is not part of Hermes core.
- It only rewrites the query before `brv query`.
- It does not read, index, or process ByteRover's stored markdown corpus.
- If it is unavailable, the plugin falls back to the original `brv query` flow.

### Preferred MCP Wiring

The plugin now prefers a local stdio MCP server when `BRV_REWRITE_MCP_COMMAND` is configured.

Example:
```bash
export BRV_REWRITE_MCP_COMMAND=/home/ubuntu/memory-rewrite-mcp/.venv/bin/memory-rewrite-mcp
export BRV_REWRITE_MAX_CANDIDATES=3
export BRV_REWRITE_MAX_KEYWORDS=8
export BRV_REWRITE_LANGUAGE_HINT=zh
```

If you need to run the server as a module instead of an installed console script:
```bash
export BRV_REWRITE_MCP_COMMAND=/home/ubuntu/.hermes/hermes-agent/venv/bin/python
export BRV_REWRITE_MCP_ARGS_JSON='["-m", "memory_rewrite_mcp.mcp_server"]'
export BRV_REWRITE_MCP_PYTHONPATH=/home/ubuntu/memory-rewrite-mcp/src
```

### Legacy HTTP Contract

If MCP is not configured, the plugin can still call a local HTTP bridge via `BRV_REWRITE_URL`.

Request:
```json
{
  "query": "我喜欢吃什么类型的水果？请只根据你记住的信息回答。",
  "language_hint": "zh",
  "max_keywords": 8
}
```

Response:
```json
{
  "search_queries": [
    "喜欢 水果 偏好",
    "李子 酸 水果 喜欢",
    "个人偏好 水果 酸味"
  ],
  "confidence": 0.82
}
```

Contract rules:
- `search_queries` must be a non-empty array of strings.
- The plugin tries at most the first `3` rewritten candidates.
- The plugin still queries the original user prompt as a final fallback.
- The rewrite request timeout defaults to `1.5s`.
- The full prefetch budget defaults to `6s`, and can be raised with `BRV_PREFETCH_TOTAL_TIMEOUT_MS` when local rewrite plus `brv query` needs more time.

## Tools

| Tool | Description |
|------|-------------|
| `brv_query` | Search the knowledge tree |
| `brv_curate` | Store facts, decisions, patterns |
| `brv_status` | CLI version, tree stats, sync state |
