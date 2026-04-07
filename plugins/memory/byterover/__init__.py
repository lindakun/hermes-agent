"""ByteRover memory plugin — MemoryProvider interface.

Persistent memory via the ByteRover CLI (``brv``). Organizes knowledge into
a hierarchical context tree with tiered retrieval (fuzzy text → LLM-driven
search). Local-first with optional cloud sync.

Original PR #3499 by hieuntg81, adapted to MemoryProvider ABC.

Requires: ``brv`` CLI installed (npm install -g byterover-cli or
curl -fsSL https://byterover.dev/install.sh | sh).

Config via environment variables (profile-scoped via each profile's .env):
  BRV_API_KEY   — ByteRover API key (for cloud features, optional for local)
  BRV_REWRITE_MCP_COMMAND — Optional local query rewrite MCP command
  BRV_REWRITE_URL — Optional local query rewrite service URL (legacy fallback)

Working directory: $HERMES_HOME/byterover/ (profile-scoped context tree)
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import math
import shlex
import shutil
import subprocess
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional

from agent.memory_provider import MemoryProvider

logger = logging.getLogger(__name__)

# Timeouts
_QUERY_TIMEOUT = 10   # brv query — should be fast
_CURATE_TIMEOUT = 120  # brv curate — may involve LLM processing
_PREFETCH_TOTAL_TIMEOUT = 6.0
_DEFAULT_REWRITE_TIMEOUT_MS = 1500
_DEFAULT_REWRITE_MAX_CANDIDATES = 3
_DEFAULT_REWRITE_MAX_KEYWORDS = 8
_MAX_REWRITE_QUERY_LEN = 5000

# Minimum lengths to filter noise
_MIN_QUERY_LEN = 10
_MIN_OUTPUT_LEN = 20
_MIN_REWRITE_QUERY_LEN = 2
_NO_MATCH_PATTERNS = (
    "no matching knowledge found",
    "no relevant memories found",
    "the topic does not appear to be covered",
    "sources: none",
)


# ---------------------------------------------------------------------------
# brv binary resolution (cached, thread-safe)
# ---------------------------------------------------------------------------

_brv_path_lock = threading.Lock()
_cached_brv_path: Optional[str] = None


def _resolve_brv_path() -> Optional[str]:
    """Find the brv binary on PATH or well-known install locations."""
    global _cached_brv_path
    with _brv_path_lock:
        if _cached_brv_path is not None:
            return _cached_brv_path if _cached_brv_path != "" else None

    found = shutil.which("brv")
    if not found:
        home = Path.home()
        candidates = [
            home / ".brv-cli" / "bin" / "brv",
            Path("/usr/local/bin/brv"),
            home / ".npm-global" / "bin" / "brv",
        ]
        for c in candidates:
            if c.exists():
                found = str(c)
                break

    with _brv_path_lock:
        if _cached_brv_path is not None:
            return _cached_brv_path if _cached_brv_path != "" else None
        _cached_brv_path = found or ""
    return found


def _run_brv(args: List[str], timeout: int = _QUERY_TIMEOUT,
             cwd: str = None) -> dict:
    """Run a brv CLI command. Returns {success, output, error}."""
    brv_path = _resolve_brv_path()
    if not brv_path:
        return {"success": False, "error": "brv CLI not found. Install: npm install -g byterover-cli"}

    cmd = [brv_path] + args
    effective_cwd = cwd or str(_get_brv_cwd())
    Path(effective_cwd).mkdir(parents=True, exist_ok=True)

    env = os.environ.copy()
    brv_bin_dir = str(Path(brv_path).parent)
    env["PATH"] = brv_bin_dir + os.pathsep + env.get("PATH", "")

    try:
        result = subprocess.run(
            cmd, capture_output=True, text=True,
            timeout=timeout, cwd=effective_cwd, env=env,
        )
        stdout = result.stdout.strip()
        stderr = result.stderr.strip()

        if result.returncode == 0:
            return {"success": True, "output": stdout}
        return {"success": False, "error": stderr or stdout or f"brv exited {result.returncode}"}

    except subprocess.TimeoutExpired:
        return {"success": False, "error": f"brv timed out after {timeout}s"}
    except FileNotFoundError:
        global _cached_brv_path
        with _brv_path_lock:
            _cached_brv_path = None
        return {"success": False, "error": "brv CLI not found"}
    except Exception as e:
        return {"success": False, "error": str(e)}


def _get_brv_cwd() -> Path:
    """Profile-scoped working directory for the brv context tree."""
    from hermes_constants import get_hermes_home
    return get_hermes_home() / "byterover"


def _env_int(name: str, default: int, *, minimum: int = 1, maximum: int = 60_000) -> int:
    value = os.environ.get(name)
    if value is None:
        return default
    try:
        parsed = int(value)
    except ValueError:
        logger.debug("Invalid integer for %s: %r", name, value)
        return default
    return max(minimum, min(parsed, maximum))


def _env_json_list(name: str) -> List[str]:
    value = os.environ.get(name, "").strip()
    if not value:
        return []
    try:
        parsed = json.loads(value)
    except json.JSONDecodeError:
        logger.debug("Invalid JSON list for %s", name)
        return []
    if not isinstance(parsed, list):
        logger.debug("Expected JSON list for %s", name)
        return []
    return [str(item) for item in parsed if isinstance(item, (str, int, float))]


def _env_json_dict(name: str) -> Dict[str, str]:
    value = os.environ.get(name, "").strip()
    if not value:
        return {}
    try:
        parsed = json.loads(value)
    except json.JSONDecodeError:
        logger.debug("Invalid JSON object for %s", name)
        return {}
    if not isinstance(parsed, dict):
        logger.debug("Expected JSON object for %s", name)
        return {}
    return {str(key): str(val) for key, val in parsed.items() if val is not None}


def _collect_mcp_text_blocks(blocks: Any) -> str:
    parts: List[str] = []
    for block in blocks or []:
        text = getattr(block, "text", None)
        if isinstance(text, str) and text.strip():
            parts.append(text)
    return "\n".join(parts).strip()


def _call_rewrite_mcp(command: str, args: List[str], env: Dict[str, str], tool_name: str,
                      payload: Dict[str, Any], timeout_ms: int) -> Dict[str, Any]:
    try:
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client
    except ImportError:
        logger.debug("mcp package unavailable for ByteRover rewrite")
        return {}

    async def _call() -> Dict[str, Any]:
        server_params = StdioServerParameters(
            command=command,
            args=args,
            env=env or None,
        )
        async with stdio_client(server_params) as (read_stream, write_stream):
            async with ClientSession(read_stream, write_stream) as session:
                await session.initialize()
                result = await session.call_tool(tool_name, arguments=payload)
                if getattr(result, "isError", False):
                    logger.debug("ByteRover MCP rewrite tool returned an error")
                    return {}
                raw_text = _collect_mcp_text_blocks(getattr(result, "content", None))
                if not raw_text:
                    return {}
                try:
                    decoded = json.loads(raw_text)
                except json.JSONDecodeError:
                    logger.debug("ByteRover MCP rewrite tool returned non-JSON text")
                    return {}
                return decoded if isinstance(decoded, dict) else {}

    loop = asyncio.new_event_loop()
    try:
        asyncio.set_event_loop(loop)
        return loop.run_until_complete(asyncio.wait_for(_call(), timeout=timeout_ms / 1000.0))
    except Exception as exc:
        logger.debug("ByteRover MCP rewrite request failed: %s", exc)
        return {}
    finally:
        try:
            loop.run_until_complete(loop.shutdown_asyncgens())
        except Exception:
            pass
        asyncio.set_event_loop(None)
        loop.close()


def _prefetch_total_timeout_seconds() -> float:
    return _env_int(
        "BRV_PREFETCH_TOTAL_TIMEOUT_MS",
        int(_PREFETCH_TOTAL_TIMEOUT * 1000),
        minimum=1000,
        maximum=60000,
    ) / 1000.0


def _dedupe_candidates(values: List[str], *, limit: int) -> List[str]:
    candidates: List[str] = []
    seen = set()
    for value in values:
        if not isinstance(value, str):
            continue
        normalized = value.strip()
        if len(normalized) < _MIN_REWRITE_QUERY_LEN:
            continue
        key = normalized.casefold()
        if key in seen:
            continue
        seen.add(key)
        candidates.append(normalized)
        if len(candidates) >= limit:
            break
    return candidates


def _extract_query_output(result: dict) -> str:
    if not result.get("success"):
        return ""
    output = result.get("output", "").strip()
    if len(output) < _MIN_OUTPUT_LEN:
        return ""
    lowered = output.casefold()
    if any(pattern in lowered for pattern in _NO_MATCH_PATTERNS):
        return ""
    return output


# ---------------------------------------------------------------------------
# Tool schemas
# ---------------------------------------------------------------------------

QUERY_SCHEMA = {
    "name": "brv_query",
    "description": (
        "Search ByteRover's persistent knowledge tree for relevant context. "
        "Returns memories, project knowledge, architectural decisions, and "
        "patterns from previous sessions. Use for any question where past "
        "context would help."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "query": {"type": "string", "description": "What to search for."},
        },
        "required": ["query"],
    },
}

CURATE_SCHEMA = {
    "name": "brv_curate",
    "description": (
        "Store important information in ByteRover's persistent knowledge tree. "
        "Use for architectural decisions, bug fixes, user preferences, project "
        "patterns — anything worth remembering across sessions. ByteRover's LLM "
        "automatically categorizes and organizes the memory."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "content": {"type": "string", "description": "The information to remember."},
        },
        "required": ["content"],
    },
}

STATUS_SCHEMA = {
    "name": "brv_status",
    "description": "Check ByteRover status — CLI version, context tree stats, cloud sync state.",
    "parameters": {"type": "object", "properties": {}, "required": []},
}


# ---------------------------------------------------------------------------
# MemoryProvider implementation
# ---------------------------------------------------------------------------

class ByteRoverMemoryProvider(MemoryProvider):
    """ByteRover persistent memory via the brv CLI."""

    def __init__(self):
        self._cwd = ""
        self._session_id = ""
        self._turn_count = 0
        self._sync_thread: Optional[threading.Thread] = None

    @property
    def name(self) -> str:
        return "byterover"

    def is_available(self) -> bool:
        """Check if brv CLI is installed. No network calls."""
        return _resolve_brv_path() is not None

    def get_config_schema(self):
        return [
            {
                "key": "api_key",
                "description": "ByteRover API key (optional, for cloud sync)",
                "secret": True,
                "env_var": "BRV_API_KEY",
                "url": "https://app.byterover.dev",
            },
            {
                "key": "rewrite_mcp_command",
                "description": "Optional local query rewrite MCP command for improving ByteRover recall",
                "secret": False,
                "env_var": "BRV_REWRITE_MCP_COMMAND",
            },
            {
                "key": "rewrite_url",
                "description": "Optional local query rewrite service URL for improving ByteRover recall",
                "secret": False,
                "env_var": "BRV_REWRITE_URL",
            },
        ]

    def initialize(self, session_id: str, **kwargs) -> None:
        self._cwd = str(_get_brv_cwd())
        self._session_id = session_id
        self._turn_count = 0
        Path(self._cwd).mkdir(parents=True, exist_ok=True)

    def system_prompt_block(self) -> str:
        if not _resolve_brv_path():
            return ""
        return (
            "# ByteRover Memory\n"
            "Active. Persistent knowledge tree with hierarchical context.\n"
            "Use brv_query to search past knowledge, brv_curate to store "
            "important facts, brv_status to check state."
        )

    def _rewrite_query_via_mcp(self, query: str, *, timeout_ms: int,
                               max_candidates: int, max_keywords: int) -> List[str]:
        command = os.environ.get("BRV_REWRITE_MCP_COMMAND", "").strip()
        if not command:
            return []

        args = _env_json_list("BRV_REWRITE_MCP_ARGS_JSON")
        if not args:
            raw_args = os.environ.get("BRV_REWRITE_MCP_ARGS", "").strip()
            args = shlex.split(raw_args) if raw_args else []

        env = os.environ.copy()
        pythonpath = os.environ.get("BRV_REWRITE_MCP_PYTHONPATH", "").strip()
        if pythonpath:
            existing = env.get("PYTHONPATH", "")
            env["PYTHONPATH"] = (
                pythonpath if not existing else pythonpath + os.pathsep + existing
            )
        env.update(_env_json_dict("BRV_REWRITE_MCP_ENV_JSON"))

        tool_name = os.environ.get("BRV_REWRITE_MCP_TOOL", "rewrite_query").strip() or "rewrite_query"
        payload = {
            "query": query.strip()[:_MAX_REWRITE_QUERY_LEN],
            "language_hint": os.environ.get("BRV_REWRITE_LANGUAGE_HINT", "auto") or "auto",
            "max_keywords": max_keywords,
        }
        decoded = _call_rewrite_mcp(command, args, env, tool_name, payload, timeout_ms)
        candidates = decoded.get("search_queries") if isinstance(decoded, dict) else None
        if not isinstance(candidates, list):
            return []
        return _dedupe_candidates(candidates, limit=max_candidates)

    def _rewrite_query_via_http(self, query: str, *, timeout_ms: int,
                                max_candidates: int, max_keywords: int) -> List[str]:
        rewrite_url = os.environ.get("BRV_REWRITE_URL", "").strip()
        if not rewrite_url:
            return []

        payload = json.dumps(
            {
                "query": query.strip()[:_MAX_REWRITE_QUERY_LEN],
                "language_hint": os.environ.get("BRV_REWRITE_LANGUAGE_HINT", "auto") or "auto",
                "max_keywords": max_keywords,
            }
        ).encode("utf-8")
        request = urllib.request.Request(
            rewrite_url,
            data=payload,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=timeout_ms / 1000.0) as response:
                body = response.read().decode("utf-8")
        except (urllib.error.URLError, TimeoutError, ValueError) as exc:
            logger.debug("ByteRover rewrite request failed: %s", exc)
            return []

        try:
            decoded = json.loads(body)
        except json.JSONDecodeError as exc:
            logger.debug("ByteRover rewrite response was not valid JSON: %s", exc)
            return []

        candidates = decoded.get("search_queries")
        if not isinstance(candidates, list):
            logger.debug("ByteRover rewrite response missing search_queries list")
            return []
        return _dedupe_candidates(candidates, limit=max_candidates)

    def _rewrite_query(self, query: str) -> List[str]:
        timeout_ms = _env_int(
            "BRV_REWRITE_TIMEOUT_MS",
            _DEFAULT_REWRITE_TIMEOUT_MS,
            minimum=100,
            maximum=10_000,
        )
        max_candidates = _env_int(
            "BRV_REWRITE_MAX_CANDIDATES",
            _DEFAULT_REWRITE_MAX_CANDIDATES,
            minimum=1,
            maximum=10,
        )
        max_keywords = _env_int(
            "BRV_REWRITE_MAX_KEYWORDS",
            _DEFAULT_REWRITE_MAX_KEYWORDS,
            minimum=1,
            maximum=32,
        )

        candidates = self._rewrite_query_via_mcp(
            query,
            timeout_ms=timeout_ms,
            max_candidates=max_candidates,
            max_keywords=max_keywords,
        )
        if candidates:
            return candidates
        return self._rewrite_query_via_http(
            query,
            timeout_ms=timeout_ms,
            max_candidates=max_candidates,
            max_keywords=max_keywords,
        )

    def _query_candidates(self, candidates: List[str], *, started_at: Optional[float] = None) -> str:
        start = started_at if started_at is not None else time.monotonic()
        limit = max(1, len(candidates))
        for candidate in _dedupe_candidates(candidates, limit=limit):
            remaining = _prefetch_total_timeout_seconds() - (time.monotonic() - start)
            if remaining <= 0:
                logger.debug("ByteRover prefetch budget exhausted before querying %r", candidate)
                break
            timeout = max(1, min(_QUERY_TIMEOUT, math.ceil(remaining)))
            result = _run_brv(
                ["query", "--", candidate[:_MAX_REWRITE_QUERY_LEN]],
                timeout=timeout,
                cwd=self._cwd,
            )
            output = _extract_query_output(result)
            if output:
                return f"## ByteRover Context\n{output}"
        return ""

    def prefetch(self, query: str, *, session_id: str = "") -> str:
        """Run brv query synchronously before the agent's first LLM call.

        If a local query rewrite service is configured, try rewritten keyword
        candidates first and fall back to the original query.
        """
        if not query or len(query.strip()) < _MIN_QUERY_LEN:
            return ""
        start = time.monotonic()
        original_query = query.strip()
        candidates = self._rewrite_query(original_query)
        candidates.append(original_query)
        return self._query_candidates(candidates, started_at=start)

    def queue_prefetch(self, query: str, *, session_id: str = "") -> None:
        """No-op: prefetch() now runs synchronously at turn start."""
        pass

    def sync_turn(self, user_content: str, assistant_content: str, *, session_id: str = "") -> None:
        """Curate the conversation turn in background (non-blocking)."""
        self._turn_count += 1

        # Only curate substantive turns
        if len(user_content.strip()) < _MIN_QUERY_LEN:
            return

        def _sync():
            try:
                combined = f"User: {user_content[:2000]}\nAssistant: {assistant_content[:2000]}"
                _run_brv(
                    ["curate", "--", combined],
                    timeout=_CURATE_TIMEOUT, cwd=self._cwd,
                )
            except Exception as e:
                logger.debug("ByteRover sync failed: %s", e)

        # Wait for previous sync
        if self._sync_thread and self._sync_thread.is_alive():
            self._sync_thread.join(timeout=5.0)

        self._sync_thread = threading.Thread(
            target=_sync, daemon=True, name="brv-sync"
        )
        self._sync_thread.start()

    def on_memory_write(self, action: str, target: str, content: str) -> None:
        """Mirror built-in memory writes to ByteRover."""
        if action not in ("add", "replace") or not content:
            return

        def _write():
            try:
                label = "User profile" if target == "user" else "Agent memory"
                _run_brv(
                    ["curate", "--", f"[{label}] {content}"],
                    timeout=_CURATE_TIMEOUT, cwd=self._cwd,
                )
            except Exception as e:
                logger.debug("ByteRover memory mirror failed: %s", e)

        t = threading.Thread(target=_write, daemon=True, name="brv-memwrite")
        t.start()

    def on_pre_compress(self, messages: List[Dict[str, Any]]) -> str:
        """Extract insights before context compression discards turns."""
        if not messages:
            return ""

        # Build a summary of messages about to be compressed
        parts = []
        for msg in messages[-10:]:  # last 10 messages
            role = msg.get("role", "")
            content = msg.get("content", "")
            if isinstance(content, str) and content.strip() and role in ("user", "assistant"):
                parts.append(f"{role}: {content[:500]}")

        if not parts:
            return ""

        combined = "\n".join(parts)

        def _flush():
            try:
                _run_brv(
                    ["curate", "--", f"[Pre-compression context]\n{combined}"],
                    timeout=_CURATE_TIMEOUT, cwd=self._cwd,
                )
                logger.info("ByteRover pre-compression flush: %d messages", len(parts))
            except Exception as e:
                logger.debug("ByteRover pre-compression flush failed: %s", e)

        t = threading.Thread(target=_flush, daemon=True, name="brv-flush")
        t.start()
        return ""

    def get_tool_schemas(self) -> List[Dict[str, Any]]:
        return [QUERY_SCHEMA, CURATE_SCHEMA, STATUS_SCHEMA]

    def handle_tool_call(self, tool_name: str, args: dict, **kwargs) -> str:
        if tool_name == "brv_query":
            return self._tool_query(args)
        elif tool_name == "brv_curate":
            return self._tool_curate(args)
        elif tool_name == "brv_status":
            return self._tool_status()
        return json.dumps({"error": f"Unknown tool: {tool_name}"})

    def shutdown(self) -> None:
        if self._sync_thread and self._sync_thread.is_alive():
            self._sync_thread.join(timeout=10.0)

    # -- Tool implementations ------------------------------------------------

    def _tool_query(self, args: dict) -> str:
        query = args.get("query", "")
        if not query:
            return json.dumps({"error": "query is required"})

        result = _run_brv(
            ["query", "--", query.strip()[:_MAX_REWRITE_QUERY_LEN]],
            timeout=_QUERY_TIMEOUT, cwd=self._cwd,
        )

        if not result["success"]:
            return json.dumps({"error": result.get("error", "Query failed")})

        output = result.get("output", "").strip()
        if not output or len(output) < _MIN_OUTPUT_LEN:
            return json.dumps({"result": "No relevant memories found."})

        # Truncate very long results
        if len(output) > 8000:
            output = output[:8000] + "\n\n[... truncated]"

        return json.dumps({"result": output})

    def _tool_curate(self, args: dict) -> str:
        content = args.get("content", "")
        if not content:
            return json.dumps({"error": "content is required"})

        result = _run_brv(
            ["curate", "--", content],
            timeout=_CURATE_TIMEOUT, cwd=self._cwd,
        )

        if not result["success"]:
            return json.dumps({"error": result.get("error", "Curate failed")})

        return json.dumps({"result": "Memory curated successfully."})

    def _tool_status(self) -> str:
        result = _run_brv(["status"], timeout=15, cwd=self._cwd)
        if not result["success"]:
            return json.dumps({"error": result.get("error", "Status check failed")})
        return json.dumps({"status": result.get("output", "")})


# ---------------------------------------------------------------------------
# Plugin entry point
# ---------------------------------------------------------------------------

def register(ctx) -> None:
    """Register ByteRover as a memory provider plugin."""
    ctx.register_memory_provider(ByteRoverMemoryProvider())
