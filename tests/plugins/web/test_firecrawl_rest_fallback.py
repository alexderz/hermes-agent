"""Firecrawl direct REST fallback when the ``firecrawl-py`` SDK is not installed.

Direct Firecrawl config (key and/or self-hosted URL) must still work over plain HTTP: Bearer REST
requests to ``{api_url}/v2/{search,scrape}``, never a silent cloud or managed-gateway egress when
``FIRECRAWL_API_URL`` is set.
"""

from __future__ import annotations

import asyncio

import httpx
import pytest

from plugins.web.firecrawl import provider as firecrawl_provider
from tools import web_tools

SELF_HOSTED = "https://firecrawl.internal.test"
API_KEY = "fc-secret-token"
CLOUD = "https://api.firecrawl.dev"


class _PostRecorder:
    """Fake ``httpx.post`` that records calls and answers from *handler*."""

    def __init__(self, handler):
        self.calls: list[dict] = []
        self._handler = handler

    def __call__(self, url, **kwargs):
        self.calls.append({"url": url, **kwargs})
        payload = self._handler(url)
        if isinstance(payload, httpx.Response):
            return payload
        return httpx.Response(200, json=payload, request=httpx.Request("POST", url))


def _ok_payload(url: str) -> dict:
    if url.endswith("/v2/search"):
        return {"success": True, "data": {"web": [
            {"title": "Result", "url": "https://example.test", "description": "d"},
        ]}}
    return {"success": True, "data": {
        "markdown": "# Hi",
        "html": "<h1>Hi</h1>",
        "metadata": {
            "title": "Hi",
            "url": "https://example.com/final",
            "sourceURL": "https://example.com/start",
            "statusCode": 200,
        },
    }}


@pytest.fixture(autouse=True)
def _clean_firecrawl_state(monkeypatch):
    """Fresh client cache, no inherited credentials/gateway env, permissive URL gates."""
    monkeypatch.setattr(web_tools, "_firecrawl_client", None, raising=False)
    monkeypatch.setattr(web_tools, "_firecrawl_client_config", None, raising=False)
    monkeypatch.setattr(firecrawl_provider, "check_website_access", lambda url: None)
    monkeypatch.setattr(firecrawl_provider, "is_safe_url", lambda url: True)
    for var in (
        "FIRECRAWL_API_KEY",
        "FIRECRAWL_API_URL",
        "FIRECRAWL_GATEWAY_URL",
        "TOOL_GATEWAY_DOMAIN",
        "TOOL_GATEWAY_SCHEME",
        "TOOL_GATEWAY_USER_TOKEN",
    ):
        monkeypatch.delenv(var, raising=False)


@pytest.fixture
def no_sdk(monkeypatch):
    """Make the lazy ``firecrawl.Firecrawl`` proxy behave like a missing package."""
    def _missing():
        raise ImportError("firecrawl-py is not installed")

    monkeypatch.setattr(firecrawl_provider, "_load_firecrawl_cls", _missing)


def test_self_hosted_scrape_and_search_use_bearer_rest(monkeypatch, no_sdk):
    monkeypatch.setenv("FIRECRAWL_API_URL", SELF_HOSTED + "/")  # trailing slash stripped
    monkeypatch.setenv("FIRECRAWL_API_KEY", API_KEY)
    post = _PostRecorder(_ok_payload)
    monkeypatch.setattr(firecrawl_provider.httpx, "post", post)

    provider = firecrawl_provider.FirecrawlWebSearchProvider()

    search = provider.search("query", limit=3)
    assert search["success"] is True
    assert search["data"]["web"][0]["url"] == "https://example.test"

    [entry] = asyncio.run(provider.extract(["https://example.com/start"]))
    assert "error" not in entry
    assert entry["url"] == "https://example.com/final"
    assert entry["content"] == "# Hi"
    assert entry["metadata"]["sourceURL"] == "https://example.com/start"

    assert [call["url"] for call in post.calls] == [f"{SELF_HOSTED}/v2/search", f"{SELF_HOSTED}/v2/scrape"]
    for call in post.calls:
        assert call["headers"] == {"Content-Type": "application/json", "Authorization": f"Bearer {API_KEY}"}
        assert call["timeout"] == 60.0
    assert post.calls[0]["json"] == {"query": "query", "limit": 3}
    assert post.calls[1]["json"] == {"url": "https://example.com/start", "formats": ["markdown", "html"], "timeout": 60_000}
    assert isinstance(web_tools._firecrawl_client, firecrawl_provider._DirectRestFirecrawlClient)


def test_self_hosted_scrape_markdown_html_and_origin_404(monkeypatch, no_sdk):
    monkeypatch.setenv("FIRECRAWL_API_URL", SELF_HOSTED)
    monkeypatch.setenv("FIRECRAWL_API_KEY", API_KEY)
    responses = {
        "ok": {"success": True, "data": {
            "markdown": "# MD",
            "html": "<p>HTML</p>",
            "metadata": {"url": "https://example.com/final", "sourceURL": "https://example.com/start", "statusCode": 200},
        }},
        "missing": {"success": True, "data": {
            "markdown": "",
            "html": "<html>not found</html>",
            "metadata": {"url": "https://example.com/missing", "sourceURL": "https://example.com/missing", "statusCode": 404},
        }},
    }

    def _post(url, **kwargs):
        key = "missing" if kwargs["json"]["url"].endswith("missing") else "ok"
        return httpx.Response(200, json=responses[key], request=httpx.Request("POST", url))

    monkeypatch.setattr(firecrawl_provider.httpx, "post", _post)
    provider = firecrawl_provider.FirecrawlWebSearchProvider()

    [markdown] = asyncio.run(provider.extract(["https://example.com/start"], format="markdown"))
    assert markdown["content"] == "# MD"
    assert markdown["url"] == "https://example.com/final"
    assert "error" not in markdown

    [html] = asyncio.run(provider.extract(["https://example.com/start"], format="html"))
    assert html["content"] == "<p>HTML</p>"

    [missing] = asyncio.run(provider.extract(["https://example.com/missing"]))
    assert missing["error"] == "HTTP 404 from origin"
    assert missing["content"] == "<html>not found</html>"
    assert missing["url"] == "https://example.com/missing"


@pytest.mark.parametrize("status", [401, 403, 501])
def test_http_error_reports_status_and_never_leaks_key(monkeypatch, no_sdk, status):
    monkeypatch.setenv("FIRECRAWL_API_URL", SELF_HOSTED)
    monkeypatch.setenv("FIRECRAWL_API_KEY", API_KEY)

    def _post(url, **_kwargs):
        return httpx.Response(status, text=f"vendor denied {status}\n", request=httpx.Request("POST", url))

    monkeypatch.setattr(firecrawl_provider.httpx, "post", _post)

    client = firecrawl_provider._get_firecrawl_client("search")
    assert isinstance(client, firecrawl_provider._DirectRestFirecrawlClient)
    with pytest.raises(httpx.HTTPStatusError) as excinfo:
        client.search(query="q", limit=1)
    assert str(excinfo.value) == f"HTTP {status}: vendor denied {status}"
    assert API_KEY not in str(excinfo.value)
    assert API_KEY not in repr(client)
    assert "***" in repr(client)

    provider = firecrawl_provider.FirecrawlWebSearchProvider()
    result = provider.search("q", limit=1)
    assert result["success"] is False
    assert f"HTTP {status}" in result["error"]
    assert API_KEY not in result["error"]

    [entry] = asyncio.run(provider.extract(["https://example.com/x"]))
    assert f"HTTP {status}" in entry["error"]
    assert API_KEY not in entry["error"]


def test_client_side_timeout_returns_clean_timeout_entry(monkeypatch, no_sdk):
    monkeypatch.setenv("FIRECRAWL_API_URL", SELF_HOSTED)
    monkeypatch.setenv("FIRECRAWL_API_KEY", API_KEY)

    def _post(url, **_kwargs):
        raise httpx.ReadTimeout("timed out", request=httpx.Request("POST", url))

    monkeypatch.setattr(firecrawl_provider.httpx, "post", _post)

    [entry] = asyncio.run(firecrawl_provider.FirecrawlWebSearchProvider().extract(["https://example.com/slow"]))
    assert entry["error"] == firecrawl_provider._SCRAPE_TIMEOUT_MSG
    assert entry["url"] == "https://example.com/slow"
    assert API_KEY not in entry["error"]


def test_self_hosted_without_key_omits_authorization(monkeypatch, no_sdk):
    monkeypatch.setenv("FIRECRAWL_API_URL", SELF_HOSTED)
    post = _PostRecorder(_ok_payload)
    monkeypatch.setattr(firecrawl_provider.httpx, "post", post)

    client = firecrawl_provider._get_firecrawl_client("extract")
    assert isinstance(client, firecrawl_provider._DirectRestFirecrawlClient)
    client.search(query="q", limit=2)
    client.scrape(url="https://example.com", formats=["markdown"])

    assert [call["url"] for call in post.calls] == [f"{SELF_HOSTED}/v2/search", f"{SELF_HOSTED}/v2/scrape"]
    for call in post.calls:
        assert call["headers"] == {"Content-Type": "application/json"}
        assert "Authorization" not in call["headers"]


def test_cloud_key_without_url_targets_cloud_with_bearer(monkeypatch, no_sdk):
    monkeypatch.setenv("FIRECRAWL_API_KEY", API_KEY)
    post = _PostRecorder(_ok_payload)
    monkeypatch.setattr(firecrawl_provider.httpx, "post", post)

    client = firecrawl_provider._get_firecrawl_client("search")
    assert isinstance(client, firecrawl_provider._DirectRestFirecrawlClient)
    assert client.api_url == CLOUD

    client.search(query="q", limit=1)
    call = post.calls[0]
    assert call["url"] == f"{CLOUD}/v2/search"
    assert call["headers"] == {"Content-Type": "application/json", "Authorization": f"Bearer {API_KEY}"}
    assert call["timeout"] == 60.0


@pytest.mark.parametrize("with_key", [False, True], ids=["no-key", "with-key"])
@pytest.mark.parametrize(
    "web_config",
    [None, {"backend": "firecrawl"}, {"extract_backend": "firecrawl"}],
    ids=["unconfigured", "backend-firecrawl", "extract-backend-firecrawl"],
)
def test_self_hosted_url_never_egresses_to_cloud_or_gateway(monkeypatch, no_sdk, with_key, web_config):
    monkeypatch.setenv("FIRECRAWL_API_URL", SELF_HOSTED)
    if with_key:
        monkeypatch.setenv("FIRECRAWL_API_KEY", API_KEY)
    # A ready managed gateway must not hijack an explicit self-hosted URL.
    monkeypatch.setenv("TOOL_GATEWAY_USER_TOKEN", "nous-token")
    monkeypatch.setenv("FIRECRAWL_GATEWAY_URL", "https://gateway.invalid")
    monkeypatch.setattr("tools.tool_backend_helpers.managed_nous_tools_enabled", lambda **kw: True)
    monkeypatch.setattr("tools.managed_tool_gateway.managed_nous_tools_enabled", lambda **kw: True)
    assert firecrawl_provider._is_tool_gateway_ready() is True
    if web_config is not None:
        monkeypatch.setattr(web_tools, "_load_web_config", lambda: dict(web_config))
    post = _PostRecorder(_ok_payload)
    monkeypatch.setattr(firecrawl_provider.httpx, "post", post)

    provider = firecrawl_provider.FirecrawlWebSearchProvider()
    assert provider.search("query", limit=2)["success"] is True
    [entry] = asyncio.run(provider.extract(["https://example.com/start"]))
    assert "error" not in entry

    assert [call["url"] for call in post.calls] == [f"{SELF_HOSTED}/v2/search", f"{SELF_HOSTED}/v2/scrape"]
    assert not any("api.firecrawl.dev" in call["url"] or "gateway.invalid" in call["url"] for call in post.calls)
    expected_auth = f"Bearer {API_KEY}" if with_key else None
    for call in post.calls:
        assert call["headers"].get("Authorization") == expected_auth
    assert firecrawl_provider.is_managed_route("search") is False
    assert firecrawl_provider.is_managed_route("extract") is False


def test_keyless_mode_unchanged_uses_keyless_client_without_auth(monkeypatch):
    monkeypatch.setattr(web_tools, "_load_web_config", lambda: {"backend": "firecrawl"})
    monkeypatch.setattr("tools.managed_tool_gateway.read_nous_access_token", lambda: None)
    monkeypatch.setattr("tools.managed_tool_gateway.peek_nous_access_token", lambda: None)
    post = _PostRecorder(_ok_payload)
    monkeypatch.setattr(firecrawl_provider.httpx, "post", post)

    client = firecrawl_provider._get_firecrawl_client("search")
    assert type(client) is firecrawl_provider._KeylessFirecrawlClient
    assert client.api_url == CLOUD
    assert client.search(query="q", limit=1)["success"] is True
    call = post.calls[0]
    assert call["url"] == f"{CLOUD}/v2/search"
    assert call["headers"] == {"Content-Type": "application/json"}
    assert "Authorization" not in call["headers"]


def test_monkeypatched_sdk_firecrawl_path_unchanged(monkeypatch):
    monkeypatch.setenv("FIRECRAWL_API_URL", SELF_HOSTED)
    monkeypatch.setenv("FIRECRAWL_API_KEY", API_KEY)
    sentinel = object()
    recorded = {}

    def fake_firecrawl(**kwargs):
        recorded.update(kwargs)
        return sentinel

    monkeypatch.setattr(firecrawl_provider, "Firecrawl", fake_firecrawl)

    def _never_post(*_args, **_kwargs):
        raise AssertionError("REST fallback should not run when the SDK path succeeds")

    monkeypatch.setattr(firecrawl_provider.httpx, "post", _never_post)

    assert firecrawl_provider._get_firecrawl_client("search") is sentinel
    assert recorded == {
        "api_key": API_KEY,
        "api_url": SELF_HOSTED,
        "timeout": firecrawl_provider._REQUEST_TIMEOUT_S,
    }


def test_monkeypatched_sdk_import_error_is_not_masked(monkeypatch):
    monkeypatch.setenv("FIRECRAWL_API_URL", SELF_HOSTED)
    monkeypatch.setenv("FIRECRAWL_API_KEY", API_KEY)

    def broken_sdk(**_kwargs):
        raise ImportError("stubbed SDK import failure")

    monkeypatch.setattr(firecrawl_provider, "Firecrawl", broken_sdk)
    with pytest.raises(ImportError, match="stubbed SDK import failure"):
        firecrawl_provider._get_firecrawl_client("search")
    assert web_tools._firecrawl_client is None


def test_client_cache_invalidates_when_url_or_key_changes(monkeypatch, no_sdk):
    monkeypatch.setenv("FIRECRAWL_API_URL", SELF_HOSTED)
    monkeypatch.setenv("FIRECRAWL_API_KEY", "fc-key-1")
    post = _PostRecorder(_ok_payload)
    monkeypatch.setattr(firecrawl_provider.httpx, "post", post)

    first = firecrawl_provider._get_firecrawl_client("search")
    assert firecrawl_provider._get_firecrawl_client("search") is first
    assert isinstance(first, firecrawl_provider._DirectRestFirecrawlClient)

    monkeypatch.setenv("FIRECRAWL_API_URL", "https://firecrawl-2.internal.test")
    second = firecrawl_provider._get_firecrawl_client("search")
    assert second is not first
    assert second.api_url == "https://firecrawl-2.internal.test"
    second.search(query="q", limit=1)
    assert post.calls[-1]["url"] == "https://firecrawl-2.internal.test/v2/search"
    assert post.calls[-1]["headers"]["Authorization"] == "Bearer fc-key-1"

    monkeypatch.setenv("FIRECRAWL_API_KEY", "fc-key-2")
    third = firecrawl_provider._get_firecrawl_client("search")
    assert third is not second
    third.search(query="q", limit=1)
    assert post.calls[-1]["url"] == "https://firecrawl-2.internal.test/v2/search"
    assert post.calls[-1]["headers"]["Authorization"] == "Bearer fc-key-2"


def test_direct_rest_client_repr_masks_api_key():
    client = firecrawl_provider._DirectRestFirecrawlClient(api_url=SELF_HOSTED, api_key=API_KEY)
    text = repr(client)
    assert API_KEY not in text
    assert "***" in text
    assert SELF_HOSTED in text


def test_missing_sdk_does_not_prompt_pm_ensure_import(monkeypatch):
    import sys
    from types import SimpleNamespace

    monkeypatch.setenv("FIRECRAWL_API_URL", SELF_HOSTED)
    monkeypatch.setenv("FIRECRAWL_API_KEY", API_KEY)
    monkeypatch.setattr(firecrawl_provider, "_FIRECRAWL_CLS_CACHE", None)
    monkeypatch.delitem(sys.modules, "firecrawl", raising=False)
    monkeypatch.setattr(firecrawl_provider.importlib.util, "find_spec", lambda _name: None)

    def _forbid_pm(*_args, **_kwargs):
        raise AssertionError("pm.ensure_import must not be called when REST fallback handles missing SDK")

    monkeypatch.setitem(sys.modules, "pm", SimpleNamespace(ensure_import=_forbid_pm))
    client = firecrawl_provider._get_firecrawl_client("extract")
    assert isinstance(client, firecrawl_provider._DirectRestFirecrawlClient)
    assert client.api_url == SELF_HOSTED
