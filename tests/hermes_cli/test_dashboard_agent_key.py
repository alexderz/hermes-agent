"""Local dashboard agent key: direct-loopback-only machine credential (dashboard_auth/agent_key.py)."""
from __future__ import annotations

import os
import secrets
from types import SimpleNamespace

import pytest

from hermes_cli.dashboard_auth import agent_key as ak


def _req(host="127.0.0.1", headers=None):
    return SimpleNamespace(client=SimpleNamespace(host=host), headers=headers or {})


def _write(path, value, mode=0o600):
    path.write_bytes(value if isinstance(value, bytes) else value.encode())
    os.chmod(path, mode)


@pytest.fixture
def key(tmp_path, monkeypatch):
    path = tmp_path / "dashboard-agent.key"
    value = secrets.token_urlsafe(32)
    _write(path, value + "\n")
    monkeypatch.setattr(ak, "key_path", lambda: path)
    ak._reset_cache_for_tests()
    yield path, value
    ak._reset_cache_for_tests()


def test_direct_loopback_accepts_key(key):
    _, value = key
    s = ak.verify_agent_key(_req(), value)
    assert s is not None and s.provider == "agent-key" and s.user_id == "agent:local"
    assert ak.verify_agent_key(_req("::1"), value) is not None


def test_wrong_key_rejected(key):
    assert ak.verify_agent_key(_req(), "x" * 43) is None
    assert ak.verify_agent_key(_req(), "") is None


@pytest.mark.parametrize("hdr", ["x-forwarded-for", "forwarded", "x-real-ip", "via", "cf-connecting-ip"])
@pytest.mark.parametrize("val", ["192.0.2.50", ""])
def test_proxied_request_rejected_even_from_loopback_even_empty(key, hdr, val):
    _, value = key
    assert ak.verify_agent_key(_req(headers={hdr: val}), value) is None


def test_remote_peer_rejected(key):
    _, value = key
    assert ak.verify_agent_key(_req("192.0.2.50"), value) is None
    assert ak.verify_agent_key(_req("localhost"), value) is None
    assert ak.verify_agent_key(SimpleNamespace(client=None, headers={}), value) is None


def test_group_readable_file_ignored(key):
    path, value = key
    os.chmod(path, 0o640)
    assert ak.verify_agent_key(_req(), value) is None


def test_chmod_after_load_is_rechecked(key):
    path, value = key
    assert ak.verify_agent_key(_req(), value) is not None
    os.chmod(path, 0o644)
    assert ak.verify_agent_key(_req(), value) is None
    os.chmod(path, 0o600)
    assert ak.verify_agent_key(_req(), value) is not None


def test_symlink_refused(key, tmp_path, monkeypatch):
    path, value = key
    link = tmp_path / "link.key"
    link.symlink_to(path)
    monkeypatch.setattr(ak, "key_path", lambda: link)
    ak._reset_cache_for_tests()
    assert ak.verify_agent_key(_req(), value) is None


def test_non_utf8_file_fails_closed_without_raising(key):
    path, _ = key
    _write(path, b"\xff\xfe" + b"a" * 60)
    assert ak.verify_agent_key(_req(), "a" * 60) is None


def test_short_key_ignored(key):
    path, _ = key
    _write(path, "short-key")
    assert ak.verify_agent_key(_req(), "short-key") is None


def test_deleting_file_revokes_and_rotation_applies(key):
    path, value = key
    assert ak.verify_agent_key(_req(), value) is not None
    new = secrets.token_urlsafe(32)
    _write(path, new)
    assert ak.verify_agent_key(_req(), value) is None
    assert ak.verify_agent_key(_req(), new) is not None
    path.unlink()
    assert ak.verify_agent_key(_req(), new) is None


def test_config_overrides_file_and_identity(tmp_path, monkeypatch):
    path = tmp_path / "elsewhere.key"
    value = secrets.token_urlsafe(32)
    _write(path, value)
    monkeypatch.setattr(ak, "_section", lambda: {"file": str(path), "user_id": "basic:alex"})
    ak._reset_cache_for_tests()
    assert ak.key_path() == path
    assert ak.verify_agent_key(_req(), value).user_id == "basic:alex"


@pytest.mark.parametrize("act_as,expected", [
    ("basic:alex", {"user_id": "alex", "provider": "basic"}),
    ("", {"user_id": "agent:local", "provider": "agent-key"}),
    ("nocolon", {"user_id": "agent:local", "provider": "agent-key"}),
    ("basic:", {"user_id": "agent:local", "provider": "agent-key"}),
    ("agent-key:x", {"user_id": "agent:local", "provider": "agent-key"}),
    ("Agent-Key:x", {"user_id": "agent:local", "provider": "agent-key"}),
    ("server-internal:server-internal", {"user_id": "agent:local", "provider": "agent-key"}),
    ("bot-desktop:x", {"user_id": "agent:local", "provider": "agent-key"}),
    (":alex", {"user_id": "agent:local", "provider": "agent-key"}),
    ("basic:alex:extra", {"user_id": "alex:extra", "provider": "basic"}),
])
def test_session_identity_act_as(key, monkeypatch, act_as, expected):
    _, value = key
    monkeypatch.setattr(ak, "_section", lambda: {"act_as": act_as})
    s = ak.verify_agent_key(_req(), value)
    assert s.provider == "agent-key"  # the credential never changes
    assert ak.session_identity(s) == expected


def test_session_identity_ignores_other_providers(monkeypatch):
    monkeypatch.setattr(ak, "_section", lambda: {"act_as": "basic:alex"})
    other = SimpleNamespace(user_id="bob", provider="nous")
    assert ak.session_identity(other) == {"user_id": "bob", "provider": "nous"}


def test_default_path_under_hermes_home(monkeypatch, tmp_path):
    monkeypatch.setattr(ak, "_section", dict)
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    assert ak.key_path() == tmp_path / "dashboard-agent.key"


def test_verifier_only_honours_key_when_asked(key, monkeypatch):
    from hermes_cli.dashboard_auth import middleware

    _, value = key
    monkeypatch.setattr(middleware, "scan_session_providers", lambda *a, **k: None)
    v = middleware._verify_access_token
    assert v(_req(), access_token=value, audit=False, allow_agent_key=True).provider == "agent-key"
    assert v(_req(), access_token=value, audit=False) is None  # cookie leg default
    assert v(_req(headers={"x-forwarded-for": "1.2.3.4"}), access_token=value, audit=False,
             allow_agent_key=True) is None


# ---- end to end through the real gated app ---------------------------------------------------


@pytest.fixture
def gated(key):
    from starlette.testclient import TestClient

    from hermes_cli import web_server
    from hermes_cli.dashboard_auth.registry import clear_providers

    clear_providers()
    state = web_server.app.state
    prev = {k: getattr(state, k, None) for k in ("bound_host", "bound_port", "auth_required")}
    state.bound_host, state.bound_port, state.auth_required = "127.0.0.1", 9119, True
    local = TestClient(web_server.app, base_url="http://127.0.0.1:9119", client=("127.0.0.1", 50000))
    remote = TestClient(web_server.app, base_url="http://127.0.0.1:9119", client=("192.0.2.50", 50000))
    yield key[1], local, remote
    clear_providers()
    for k, v in prev.items():
        setattr(state, k, v)


def test_e2e_bearer_from_loopback_passes_gate(gated):
    value, local, _ = gated
    r = local.get("/api/auth/me", headers={"Authorization": f"Bearer {value}"})
    assert r.status_code == 200 and r.json()["provider"] == "agent-key"


def test_e2e_bearer_via_proxy_or_remote_rejected(gated):
    value, local, remote = gated
    assert local.get("/api/auth/me", headers={"Authorization": f"Bearer {value}",
                                               "X-Forwarded-For": "192.0.2.50"}).status_code == 401
    assert remote.get("/api/auth/me", headers={"Authorization": f"Bearer {value}"}).status_code == 401


def test_e2e_key_in_cookie_is_not_a_login(gated):
    value, local, _ = gated
    from hermes_cli.dashboard_auth.cookies import SESSION_AT_COOKIE as ACCESS_COOKIE_NAME

    local.cookies.set(ACCESS_COOKIE_NAME, value)
    assert local.get("/api/auth/me").status_code == 401


@pytest.mark.parametrize("act_as", ["", "basic:alex"])
def test_e2e_agent_key_cannot_mint_ws_ticket(gated, monkeypatch, act_as):
    value, local, _ = gated
    monkeypatch.setattr(ak, "_section", lambda: {"act_as": act_as})
    r = local.post("/api/auth/ws-ticket", headers={"Authorization": f"Bearer {value}"})
    assert r.status_code == 403


def test_ws_token_leg_stamps_act_as_and_audits_agent_key(gated, monkeypatch):
    from hermes_cli import web_server_chat
    from hermes_cli.dashboard_auth import audit as audit_mod

    value, _, _ = gated
    monkeypatch.setattr(ak, "_section", lambda: {"act_as": "basic:alex"})
    events = []
    monkeypatch.setattr(audit_mod, "audit_log", lambda ev, **f: events.append((ev, f)))

    class _QP(dict):
        def get(self, k, default=""):
            return super().get(k, default)

    ws = SimpleNamespace(query_params=_QP(token=value), headers={},
                         client=SimpleNamespace(host="127.0.0.1"), url=SimpleNamespace(path="/api/ws"))
    assert web_server_chat._ws_auth_reason(ws) == (None, "token")
    assert ws._hermes_auth_identity == {"user_id": "alex", "provider": "basic"}
    ok = [f for ev, f in events if ev == audit_mod.AuditEvent.TOKEN_AUTH_SUCCESS]
    assert ok and ok[-1]["provider"] == "agent-key" and ok[-1]["acting_as"] == "basic:alex"
    # Through the proxy the same key is refused on the WS leg too.
    ws_proxied = SimpleNamespace(query_params=_QP(token=value), headers={"x-forwarded-for": "1.2.3.4"},
                                 client=SimpleNamespace(host="127.0.0.1"), url=SimpleNamespace(path="/api/ws"))
    assert web_server_chat._ws_auth_reason(ws_proxied)[0] is not None


@pytest.mark.parametrize("surface_name", ["dashboard", "webapp"])
def test_agent_key_checked_before_idp_and_survives_provider_outage(gated, surface_name):
    from hermes_cli import web_server, web_server_chat
    from hermes_cli.dashboard_auth.base import DashboardAuthProvider, ProviderError
    from hermes_cli.dashboard_auth.registry import clear_providers, register_provider

    value, local, _ = gated
    calls: list[tuple[str, str]] = []

    class _OutageProvider(DashboardAuthProvider):
        name = "outage-idp"
        display_name = "Outage IdP"

        def start_login(self, *, redirect_uri: str):
            raise ProviderError("idp unreachable")

        def complete_login(self, *, code: str, state: str, code_verifier: str, redirect_uri: str):
            raise ProviderError("idp unreachable")

        def verify_session(self, *, access_token: str):
            calls.append(("verify_session", access_token))
            raise ProviderError("idp unreachable")

        def issued_to_native_app(self, *, token: str) -> bool:
            calls.append(("issued_to_native_app", token))
            return True

        def refresh_session(self, *, refresh_token: str):
            raise ProviderError("idp unreachable")

        def revoke_session(self, *, refresh_token: str) -> None:
            return None

    class _QP(dict):
        def get(self, k, default=""):
            return super().get(k, default)

    prev_surface = getattr(web_server.app.state, "ui_surface", None)
    web_server.app.state.ui_surface = surface_name
    register_provider(_OutageProvider())
    try:
        # Direct loopback HTTP bearer succeeds without ever sending the key to the IdP.
        r = local.get("/api/auth/me", headers={"Authorization": f"Bearer {value}"})
        assert r.status_code == 200 and r.json()["provider"] == "agent-key"
        assert calls == []

        # Public status peek_session also avoids sending the loopback agent key to the IdP.
        r_status = local.get("/api/status", headers={"Authorization": f"Bearer {value}"})
        assert r_status.status_code == 200
        assert calls == []

        # Direct loopback WS ?token= succeeds without ever contacting the IdP.
        ws = SimpleNamespace(query_params=_QP(token=value), headers={},
                             client=SimpleNamespace(host="127.0.0.1"), url=SimpleNamespace(path="/api/ws"))
        assert web_server_chat._ws_auth_reason(ws) == (None, "token")
        assert calls == []

        # A non-agent bearer still consults the provider stack and surfaces the outage.
        bad = "not-the-agent-key-" + "x" * 32
        r_bad = local.get("/api/auth/me", headers={"Authorization": f"Bearer {bad}"})
        assert r_bad.status_code == 503
        assert any(tok == bad for _, tok in calls)
        assert not any(tok == value for _, tok in calls)

        ws_bad = SimpleNamespace(query_params=_QP(token=bad), headers={},
                                 client=SimpleNamespace(host="127.0.0.1"), url=SimpleNamespace(path="/api/ws"))
        assert web_server_chat._ws_auth_reason(ws_bad) == ("token_unavailable", "token")
    finally:
        clear_providers()
        if prev_surface is None:
            delattr(web_server.app.state, "ui_surface")
        else:
            web_server.app.state.ui_surface = prev_surface


@pytest.mark.parametrize("act_as", ["", "basic:operator"])
def test_e2e_agent_key_cannot_mint_webapp_socket_ticket(gated, monkeypatch, act_as):
    from hermes_cli import web_server

    value, local, _ = gated
    monkeypatch.setattr(ak, "_section", lambda: {"act_as": act_as})
    prev_surface = getattr(web_server.app.state, "ui_surface", None)
    web_server.app.state.ui_surface = "webapp"
    try:
        single = local.post("/api/webapp/socket-ticket?socket=gateway",
                            headers={"Authorization": f"Bearer {value}"})
        assert single.status_code == 403
        batch = local.post("/api/webapp/socket-ticket",
                           json={"sockets": ["gateway"]},
                           headers={"Authorization": f"Bearer {value}"})
        assert batch.status_code == 403
    finally:
        if prev_surface is None:
            delattr(web_server.app.state, "ui_surface")
        else:
            web_server.app.state.ui_surface = prev_surface
