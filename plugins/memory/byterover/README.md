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
| `BRV_REWRITE_URL` | No | Optional local query rewrite service URL |
| `BRV_REWRITE_TIMEOUT_MS` | No | Rewrite request timeout in milliseconds, defaults to `1500` |
| `BRV_REWRITE_MAX_CANDIDATES` | No | Max rewritten search queries to try, defaults to `3` |
| `BRV_REWRITE_MAX_KEYWORDS` | No | Passed through to the rewrite service, defaults to `8` |
| `BRV_REWRITE_LANGUAGE_HINT` | No | Optional language hint, defaults to `auto` |

Working directory: `$HERMES_HOME/byterover/` (profile-scoped).

## Optional External Query Rewrite Service

Hermes does not ship a built-in query rewrite service for ByteRover. If you want better recall for natural-language prompts, you can run a local rewrite service outside the Hermes repository and point the plugin at it with `BRV_REWRITE_URL`.

This external component is intentionally out of tree:
- It is not part of Hermes core.
- It can be implemented as a local MCP-backed bridge or a local HTTP service.
- If it is unavailable, the plugin falls back to the original `brv query` flow.

The plugin sends a `POST` request with JSON like:
```json
{
  "query": "我喜欢吃什么类型的水果？请只根据你记住的信息回答。",
  "language_hint": "zh",
  "max_keywords": 8
}
```

The plugin expects JSON like:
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
- The full prefetch budget remains capped at `6s`.

## Tools

| Tool | Description |
|------|-------------|
| `brv_query` | Search the knowledge tree |
| `brv_curate` | Store facts, decisions, patterns |
| `brv_status` | CLI version, tree stats, sync state |
