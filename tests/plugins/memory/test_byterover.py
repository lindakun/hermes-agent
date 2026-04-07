import json
import urllib.error

from plugins.memory import byterover as byterover_module
from plugins.memory.byterover import ByteRoverMemoryProvider


class FakeHTTPResponse:
    def __init__(self, payload):
        self._payload = payload

    def read(self):
        return json.dumps(self._payload).encode("utf-8")

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False


def _make_provider(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    provider = ByteRoverMemoryProvider()
    provider.initialize("test-session")
    return provider


def test_prefetch_uses_mcp_rewrite_candidates_before_original_query(monkeypatch, tmp_path):
    provider = _make_provider(tmp_path, monkeypatch)
    monkeypatch.setenv("BRV_REWRITE_MCP_COMMAND", "/usr/bin/env")

    monkeypatch.setattr(
        byterover_module,
        "_call_rewrite_mcp",
        lambda command, args, env, tool_name, payload, timeout_ms: {
            "search_queries": ["喜欢 水果 偏好", "李子 酸 水果 喜欢"]
        },
    )

    calls = []

    def fake_run(args, timeout=byterover_module._QUERY_TIMEOUT, cwd=None):
        calls.append(args)
        query = args[-1]
        if query == "喜欢 水果 偏好":
            return {"success": True, "output": "No matching knowledge found"}
        if query == "李子 酸 水果 喜欢":
            return {"success": True, "output": "User likes plums and sour fruit."}
        return {"success": True, "output": "Original query should not run"}

    monkeypatch.setattr(byterover_module, "_run_brv", fake_run)

    result = provider.prefetch("我喜欢吃什么类型的水果？请只根据你记住的信息回答。")

    assert "User likes plums and sour fruit" in result
    assert calls == [
        ["query", "--", "喜欢 水果 偏好"],
        ["query", "--", "李子 酸 水果 喜欢"],
    ]


def test_prefetch_falls_back_to_http_when_mcp_returns_no_candidates(monkeypatch, tmp_path):
    provider = _make_provider(tmp_path, monkeypatch)
    monkeypatch.setenv("BRV_REWRITE_MCP_COMMAND", "/usr/bin/env")
    monkeypatch.setenv("BRV_REWRITE_URL", "http://127.0.0.1:8787/rewrite")

    monkeypatch.setattr(
        byterover_module,
        "_call_rewrite_mcp",
        lambda command, args, env, tool_name, payload, timeout_ms: {},
    )
    monkeypatch.setattr(
        byterover_module.urllib.request,
        "urlopen",
        lambda request, timeout: FakeHTTPResponse(
            {"search_queries": ["Python GitHub 开源项目 不重复造轮子"]}
        ),
    )

    calls = []

    def fake_run(args, timeout=byterover_module._QUERY_TIMEOUT, cwd=None):
        calls.append(args)
        query = args[-1]
        if query == "Python GitHub 开源项目 不重复造轮子":
            return {"success": True, "output": "User prefers Python and GitHub OSS."}
        return {"success": True, "output": "Original query should not run"}

    monkeypatch.setattr(byterover_module, "_run_brv", fake_run)

    result = provider.prefetch("我写程序时有什么偏好？")

    assert "Python and GitHub OSS" in result
    assert calls == [["query", "--", "Python GitHub 开源项目 不重复造轮子"]]


def test_prefetch_falls_back_to_original_query_when_rewrite_unavailable(monkeypatch, tmp_path):
    provider = _make_provider(tmp_path, monkeypatch)
    monkeypatch.delenv("BRV_REWRITE_MCP_COMMAND", raising=False)
    monkeypatch.delenv("BRV_REWRITE_URL", raising=False)

    calls = []

    def fake_run(args, timeout=byterover_module._QUERY_TIMEOUT, cwd=None):
        calls.append(args)
        return {"success": True, "output": "Recovered from original query."}

    monkeypatch.setattr(byterover_module, "_run_brv", fake_run)

    result = provider.prefetch("我写程序时有什么偏好？")

    assert "Recovered from original query" in result
    assert calls == [["query", "--", "我写程序时有什么偏好？"]]


def test_prefetch_falls_back_to_original_query_when_http_rewrite_errors(monkeypatch, tmp_path):
    provider = _make_provider(tmp_path, monkeypatch)
    monkeypatch.setenv("BRV_REWRITE_URL", "http://127.0.0.1:8787/rewrite")

    def raise_url_error(request, timeout):
        raise urllib.error.URLError("rewrite offline")

    monkeypatch.setattr(byterover_module.urllib.request, "urlopen", raise_url_error)

    calls = []

    def fake_run(args, timeout=byterover_module._QUERY_TIMEOUT, cwd=None):
        calls.append(args)
        return {"success": True, "output": "Original query still works."}

    monkeypatch.setattr(byterover_module, "_run_brv", fake_run)

    result = provider.prefetch("我喜欢吃什么类型的水果？")

    assert "Original query still works" in result
    assert calls == [["query", "--", "我喜欢吃什么类型的水果？"]]


def test_prefetch_uses_original_query_when_all_candidates_miss(monkeypatch, tmp_path):
    provider = _make_provider(tmp_path, monkeypatch)
    monkeypatch.setenv("BRV_REWRITE_URL", "http://127.0.0.1:8787/rewrite")

    monkeypatch.setattr(
        byterover_module.urllib.request,
        "urlopen",
        lambda request, timeout: FakeHTTPResponse(
            {"search_queries": ["Python GitHub 开源项目 不重复造轮子"]}
        ),
    )

    calls = []

    def fake_run(args, timeout=byterover_module._QUERY_TIMEOUT, cwd=None):
        calls.append(args)
        query = args[-1]
        if query == "Python GitHub 开源项目 不重复造轮子":
            return {"success": True, "output": "No relevant memories found"}
        return {"success": True, "output": "User prefers Python and GitHub OSS."}

    monkeypatch.setattr(byterover_module, "_run_brv", fake_run)

    result = provider.prefetch("我写程序时有什么偏好？")

    assert "Python and GitHub OSS" in result
    assert calls == [
        ["query", "--", "Python GitHub 开源项目 不重复造轮子"],
        ["query", "--", "我写程序时有什么偏好？"],
    ]


def test_prefetch_ignores_invalid_http_rewrite_payload(monkeypatch, tmp_path):
    provider = _make_provider(tmp_path, monkeypatch)
    monkeypatch.setenv("BRV_REWRITE_URL", "http://127.0.0.1:8787/rewrite")

    monkeypatch.setattr(
        byterover_module.urllib.request,
        "urlopen",
        lambda request, timeout: FakeHTTPResponse({"confidence": 0.82}),
    )

    calls = []

    def fake_run(args, timeout=byterover_module._QUERY_TIMEOUT, cwd=None):
        calls.append(args)
        return {"success": True, "output": "Fallback query result."}

    monkeypatch.setattr(byterover_module, "_run_brv", fake_run)

    result = provider.prefetch("我喜欢吃什么类型的水果？")

    assert "Fallback query result" in result
    assert calls == [["query", "--", "我喜欢吃什么类型的水果？"]]
