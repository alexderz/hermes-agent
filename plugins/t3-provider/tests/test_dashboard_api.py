"""Tests for the t3-provider dashboard backend API (profile gates and validation)."""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from typing import Any

import pytest

_PLUGIN_DIR = Path(__file__).resolve().parents[1]
if str(_PLUGIN_DIR) not in sys.path:
    sys.path.insert(0, str(_PLUGIN_DIR))

def _load_dashboard_api() -> Any:
    path = _PLUGIN_DIR / "dashboard" / "plugin_api.py"
    spec = importlib.util.spec_from_file_location("t3_provider_dashboard_api_under_test", path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules["t3_provider_dashboard_api_under_test"] = mod
    spec.loader.exec_module(mod)
    return mod


plugin_api: Any = _load_dashboard_api()


class _FakeRequest:
    def __init__(self, payload: Any = None, *, raw: bytes | None = None) -> None:
        if raw is not None:
            self._raw = raw
        elif payload is None:
            self._raw = b""
        else:
            self._raw = json.dumps(payload).encode("utf-8")

    async def body(self) -> bytes:
        return self._raw


def _write_profile(home: Path, yaml_text: str) -> None:
    home.mkdir(parents=True, exist_ok=True)
    (home / "config.yaml").write_text(yaml_text, encoding="utf-8")


def _enable_profile(home: Path) -> None:
    _write_profile(
        home,
        "plugins:\n  enabled:\n    - t3-provider\n",
    )


def _payload(response: Any) -> tuple[int, dict[str, Any]]:
    if hasattr(response, "status_code"):
        return int(response.status_code), json.loads(response.body.decode("utf-8"))
    return 200, response


@pytest.fixture()
def ws(monkeypatch: pytest.MonkeyPatch):
    module = plugin_api._workspace_module()
    return module


# ── Manifest / profile gates ────────────────────────────────────────────────


def test_dashboard_manifest_is_hidden_tab_with_api() -> None:
    data = json.loads((_PLUGIN_DIR / "dashboard" / "manifest.json").read_text(encoding="utf-8"))
    assert data["name"] == "t3-provider"
    assert data["tab"] == {"hidden": True}
    assert data["api"] == "plugin_api.py"
    assert data["version"]


@pytest.mark.asyncio
async def test_routes_refuse_403_when_plugin_not_enabled_or_disabled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ws: Any
) -> None:
    home = tmp_path / "profile-a"
    monkeypatch.setattr(plugin_api, "get_hermes_home", lambda: home)

    # No config.yaml yet: opt-in plugin is disabled.
    status, body = _payload(await plugin_api.list_hosts())
    assert status == 403
    assert body == {"ok": False, "error": "plugin_disabled"}

    # Enabled list without the plugin.
    _write_profile(home, "plugins:\n  enabled:\n    - other-plugin\n")
    status, body = _payload(await plugin_api.sync_project(_FakeRequest({"project_id": "p1"})))
    assert status == 403
    assert body == {"ok": False, "error": "plugin_disabled"}

    # Explicitly disabled wins over enabled.
    _write_profile(
        home,
        "plugins:\n  enabled:\n    - t3-provider\n  disabled:\n    - t3-provider\n",
    )
    status, body = _payload(await plugin_api.open_session(_FakeRequest({"session_id": "s1"})))
    assert status == 403
    assert body == {"ok": False, "error": "plugin_disabled"}

    # plugins.entries explicit disable also refuses.
    _write_profile(
        home,
        "plugins:\n  enabled:\n    - t3-provider\n  entries:\n    t3-provider:\n      enabled: false\n",
    )
    status, body = _payload(await plugin_api.list_hosts())
    assert status == 403
    assert body == {"ok": False, "error": "plugin_disabled"}

    # Profile isolation: another profile's enabled config does not grant access.
    other = tmp_path / "profile-b"
    _enable_profile(other)
    monkeypatch.setattr(plugin_api, "get_hermes_home", lambda: other)
    status, body = _payload(await plugin_api.list_hosts())
    assert status == 200


@pytest.mark.asyncio
async def test_routes_accept_entries_enabled_true(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "profile-entries"
    _write_profile(home, "plugins:\n  entries:\n    t3-provider:\n      enabled: true\n")
    monkeypatch.setattr(plugin_api, "get_hermes_home", lambda: home)
    status, body = _payload(await plugin_api.list_hosts())
    assert status == 403 or status == 200
    # With entries enabled true the gate opens; any later failure is from host probing.
    assert body.get("error") != "plugin_disabled"


# ── GET /hosts ──────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_hosts_route_returns_safe_metadata(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ws: Any
) -> None:
    home = tmp_path / "profile-hosts"
    _write_profile(
        home,
        "plugins:\n  enabled:\n    - t3-provider\n"
        "t3_provider:\n"
        "  local_host_alias: local\n"
        "  web_url: https://t3.example.com/\n",
    )
    monkeypatch.setattr(plugin_api, "get_hermes_home", lambda: home)
    seen: dict[str, Any] = {}

    async def fake_list_hosts(**kwargs: Any) -> list[dict[str, Any]]:
        seen.update(kwargs)
        return [{"alias": "local", "url": "http://127.0.0.1:3773", "paired": True, "reachable": True}]

    monkeypatch.setattr(ws, "list_t3_hosts", fake_list_hosts)
    status, body = _payload(await plugin_api.list_hosts())
    assert status == 200
    assert body["ok"] is True
    assert body["hosts"][0]["alias"] == "local"
    assert body["default_local_host"] == "local"
    assert body["web_url"] == "https://t3.example.com"
    assert seen["hermes_home"] == home
    assert isinstance(seen["config"], dict)


# ── POST /sync-project ──────────────────────────────────────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("payload", "raw", "expected"),
    [
        ({"project_id": "p1", "unexpected": 1}, None, "unexpected_field"),
        ({"project_id": "p1", "token": "secret"}, None, "secret_field_refused"),
        ({"slug": "project-a", "password": "x"}, None, "secret_field_refused"),
        ({}, None, "invalid_selector"),
        ({"all": False}, None, "invalid_selector"),
        ({"project_id": "p1", "slug": "project-a"}, None, "invalid_selector"),
        ({"project_id": "p1", "all": True}, None, "invalid_selector"),
        ({"project_id": "p1", "with_sessions": "yes"}, None, "invalid_with_sessions"),
        ({"project_id": "p1", "dry_run": 1}, None, "invalid_dry_run"),
        ({"project_id": "p1", "host": ""}, None, "invalid_host"),
        ({"slug": 3}, None, "invalid_slug"),
        (None, b"{not-json", "invalid_json"),
        ([1, 2], None, "invalid_body"),
    ],
)
async def test_sync_project_body_validation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    ws: Any,
    payload: Any,
    raw: bytes | None,
    expected: str,
) -> None:
    home = tmp_path / "profile-validation"
    _enable_profile(home)
    monkeypatch.setattr(plugin_api, "get_hermes_home", lambda: home)
    response = await plugin_api.sync_project(_FakeRequest(payload, raw=raw))
    status, body = _payload(response)
    assert status == 400
    assert body["ok"] is False
    assert body["error"] == expected


@pytest.mark.asyncio
async def test_sync_project_dispatch_project_slug_and_all(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ws: Any
) -> None:
    home = tmp_path / "profile-sync"
    _enable_profile(home)
    monkeypatch.setattr(plugin_api, "get_hermes_home", lambda: home)
    calls: list[tuple[str, Any, dict[str, Any]]] = []

    async def fake_sync(selector: str, **kwargs: Any) -> dict[str, Any]:
        calls.append(("single", selector, kwargs))
        return {"ok": True, "project_id": "t3-proj-1", "host": kwargs.get("host") or "local"}

    async def fake_all(**kwargs: Any) -> dict[str, Any]:
        calls.append(("all", None, kwargs))
        return {"ok": True, "total": 1, "synced": 1, "failed": 0, "projects": []}

    monkeypatch.setattr(ws, "sync_project_to_t3", fake_sync)
    monkeypatch.setattr(ws, "sync_all_projects_to_t3", fake_all)

    status, body = _payload(
        await plugin_api.sync_project(
            _FakeRequest({"project_id": "p1", "host": "work-host", "with_sessions": True, "dry_run": True})
        )
    )
    assert status == 200 and body["ok"] is True
    assert calls[-1][0] == "single"
    assert calls[-1][1] == "p1"
    assert calls[-1][2]["host"] == "work-host"
    assert calls[-1][2]["with_sessions"] is True
    assert calls[-1][2]["dry_run"] is True

    status, _ = _payload(await plugin_api.sync_project(_FakeRequest({"slug": "project-a"})))
    assert status == 200
    assert calls[-1][1] == "project-a"

    status, _ = _payload(await plugin_api.sync_project(_FakeRequest({"all": True})))
    assert status == 200
    assert calls[-1][0] == "all"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("exc_factory", "expected_status", "expected_error"),
    [
        (lambda ws: ws.T3ProjectNotFoundError("missing"), 404, "project_not_found"),
        (lambda ws: ws.T3ConnectionError("down"), 503, "t3_unavailable"),
        (lambda ws: ws.T3AuthError("bad token"), 502, "t3_auth_failed"),
        (lambda ws: ws.T3RpcCallError("projects.mutate", "failed"), 502, "t3_rpc_failed"),
        (lambda ws: RuntimeError("secret-internal-traceback"), 500, "internal_error"),
    ],
)
async def test_sync_project_error_mapping_never_leaks_details(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    ws: Any,
    exc_factory: Any,
    expected_status: int,
    expected_error: str,
) -> None:
    home = tmp_path / "profile-errors"
    _enable_profile(home)
    monkeypatch.setattr(plugin_api, "get_hermes_home", lambda: home)

    async def fake_sync(selector: str, **kwargs: Any) -> dict[str, Any]:
        raise exc_factory(ws)

    monkeypatch.setattr(ws, "sync_project_to_t3", fake_sync)
    response = await plugin_api.sync_project(_FakeRequest({"project_id": "p1"}))
    status, body = _payload(response)
    assert status == expected_status
    assert body == {"ok": False, "error": expected_error}
    assert "secret" not in json.dumps(body).lower()


# ── POST /open-session ──────────────────────────────────────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("payload", "raw", "expected"),
    [
        ({}, None, "missing_session_id"),
        ({"session_id": ""}, None, "invalid_session_id"),
        ({"session_id": "s1", "access_token": "x"}, None, "secret_field_refused"),
        ({"session_id": "s1", "pairing_code": "x"}, None, "secret_field_refused"),
        ({"session_id": "s1", "unknown": True}, None, "unexpected_field"),
        ({"session_id": "s1", "force_new": "true"}, None, "invalid_force_new"),
        ({"session_id": "s1", "seed_history": 1}, None, "invalid_seed_history"),
        ({"session_id": "s1", "host": 2}, None, "invalid_host"),
        (None, b"[]", "invalid_body"),
    ],
)
async def test_open_session_body_validation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    ws: Any,
    payload: Any,
    raw: bytes | None,
    expected: str,
) -> None:
    home = tmp_path / "profile-open-validation"
    _enable_profile(home)
    monkeypatch.setattr(plugin_api, "get_hermes_home", lambda: home)
    response = await plugin_api.open_session(_FakeRequest(payload, raw=raw))
    status, body = _payload(response)
    assert status == 400
    assert body == {"ok": False, "error": expected}


@pytest.mark.asyncio
async def test_open_session_success_and_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ws: Any
) -> None:
    home = tmp_path / "profile-open"
    _enable_profile(home)
    monkeypatch.setattr(plugin_api, "get_hermes_home", lambda: home)
    seen: dict[str, Any] = {}

    async def fake_open(session_id: str, **kwargs: Any) -> dict[str, Any]:
        seen["session_id"] = session_id
        seen.update(kwargs)
        return {
            "ok": True,
            "session_id": session_id,
            "thread_id": "thr-1",
            "url": "https://t3.example.com/env-local/thr-1",
            "handoff_prompt": "redacted handoff",
        }

    monkeypatch.setattr(ws, "open_session_in_t3", fake_open)
    status, body = _payload(
        await plugin_api.open_session(
            _FakeRequest(
                {"session_id": "sess-1", "host": "local", "force_new": True, "seed_history": True}
            )
        )
    )
    assert status == 200
    assert body["ok"] is True
    assert body["thread_id"] == "thr-1"
    assert seen["session_id"] == "sess-1"
    assert seen["host"] == "local"
    assert seen["force_new"] is True
    assert seen["seed_history"] is True

    async def missing(session_id: str, **kwargs: Any) -> dict[str, Any]:
        raise ws.T3SessionNotFoundError("missing")

    monkeypatch.setattr(ws, "open_session_in_t3", missing)
    status, body = _payload(await plugin_api.open_session(_FakeRequest({"session_id": "nope"})))
    assert status == 404
    assert body == {"ok": False, "error": "session_not_found"}

    async def down(session_id: str, **kwargs: Any) -> dict[str, Any]:
        raise ws.T3ConnectionError("cannot connect to ws://secret-host")

    monkeypatch.setattr(ws, "open_session_in_t3", down)
    status, body = _payload(await plugin_api.open_session(_FakeRequest({"session_id": "sess-1"})))
    assert status == 503
    assert body == {"ok": False, "error": "t3_unavailable"}
    assert "secret-host" not in json.dumps(body)

    async def rpc_fail(session_id: str, **kwargs: Any) -> dict[str, Any]:
        raise ws.T3RpcCallError("orchestration.dispatchCommand", "thread.create failed with secret=tok")

    monkeypatch.setattr(ws, "open_session_in_t3", rpc_fail)
    status, body = _payload(await plugin_api.open_session(_FakeRequest({"session_id": "sess-1"})))
    assert status == 502
    assert body == {"ok": False, "error": "t3_rpc_failed"}
    assert "secret" not in json.dumps(body)


@pytest.mark.asyncio
async def test_sync_error_remaining_mappings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ws: Any
) -> None:
    home = tmp_path / "profile-errors-2"
    _enable_profile(home)
    monkeypatch.setattr(plugin_api, "get_hermes_home", lambda: home)
    for exc, expected_status, expected_error in (
        (ws.T3SyncError("No reachable paired local T3 host is available"), 503, "t3_unavailable"),
        (ws.T3SyncError("project has no usable workspace directory"), 400, "sync_failed"),
        (ws.T3TransportSecurityError("insecure"), 502, "t3_transport_error"),
        (ws.T3TokenStoreError("bad store"), 400, "token_store_error"),
        (ws.T3ConfigError("bad config"), 400, "invalid_config"),
    ):
        async def fake_sync(selector: str, _exc: BaseException = exc, **kwargs: Any) -> dict[str, Any]:
            raise _exc

        monkeypatch.setattr(ws, "sync_project_to_t3", fake_sync)
        status, body = _payload(await plugin_api.sync_project(_FakeRequest({"project_id": "p1"})))
        assert status == expected_status
        assert body == {"ok": False, "error": expected_error}
