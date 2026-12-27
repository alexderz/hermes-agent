"""Unit and ASGI tests for the isolated preview-origin mount subsystem (C1/C2)."""
from __future__ import annotations

import asyncio
import shutil
import sqlite3
from pathlib import Path, PurePosixPath
from types import SimpleNamespace

import pytest
from starlette.requests import Request
from starlette.testclient import TestClient

from hermes_cli import browser_credential, preview_mounts as pm, web_server, webapp_sign_in
from hermes_cli.dashboard_auth.middleware import _OTHER_PAGE_REFUSED_READS
from hermes_cli.web_routers import preview_mounts as preview_routes
from hermes_cli.web_server_file_tickets import FileAuthority

DOMAIN = "preview.example.test"
PUBLIC = "https://hermes.example.test"
ANCESTOR = "https://hermes.example.test"
_MISSING = object()


# ── helpers ──────────────────────────────────────────────────────────────────


def _config(mode: str = "subdomain", **overrides) -> pm.PreviewOriginConfig:
    values = dict(domain=DOMAIN, mode=mode, public_url=PUBLIC, frame_ancestors=(ANCESTOR,))
    values.update(overrides)
    return pm.PreviewOriginConfig(**values)


def _http_scope(path: str, host: str, method: str = "GET", *, raw_path: bytes | None = None,
                headers: tuple[tuple[str, str], ...] = (), host_headers: tuple[str, ...] | None = None,
                scheme: str = "https") -> dict:
    raw_headers = [(b"host", h.encode("latin-1")) for h in (host_headers if host_headers is not None else (host,))]
    raw_headers += [(k.lower().encode(), v.encode("latin-1")) for k, v in headers]
    return {
        "type": "http", "method": method, "path": path, "scheme": scheme,
        "raw_path": raw_path if raw_path is not None else path.encode("utf-8"),
        "query_string": b"", "headers": raw_headers, "http_version": "1.1",
        "client": ("127.0.0.1", 50000), "server": ("127.0.0.1", 9120),
    }


def _ws_scope(path: str, host: str) -> dict:
    return {
        "type": "websocket", "path": path, "scheme": "wss", "query_string": b"",
        "headers": [(b"host", host.encode("latin-1")), (b"upgrade", b"websocket")],
        "client": ("127.0.0.1", 50000), "server": ("127.0.0.1", 9120),
    }


class _Inner:
    """Dummy ASGI app recording whether the gate passed a scope through."""

    def __init__(self) -> None:
        self.calls: list[dict] = []

    async def __call__(self, scope, receive, send) -> None:
        self.calls.append(scope)
        await send({"type": "http.response.start", "status": 200, "headers": [(b"content-type", b"text/plain")]})
        await send({"type": "http.response.body", "body": b"inner"})


async def _run_asgi(gate, scope) -> list[dict]:
    sent: list[dict] = []
    delivered = False

    async def receive():
        nonlocal delivered
        if not delivered:
            delivered = True
            return {"type": "http.request", "body": b"", "more_body": False}
        await asyncio.Event().wait()

    async def send(message):
        sent.append(message)

    await gate(scope, receive, send)
    return sent


def _http_result(sent: list[dict]) -> tuple[int, dict[str, str], bytes]:
    start = next(m for m in sent if m["type"] == "http.response.start")
    headers = {k.decode().lower(): v.decode("latin-1") for k, v in start.get("headers", [])}
    body = b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body")
    return start["status"], headers, body


def _request(gate, scope) -> tuple[int, dict[str, str], bytes]:
    status, headers, body = _http_result(asyncio.run(_run_asgi(gate, scope)))
    return status, headers, body


@pytest.fixture
def env(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    hermes = tmp_path / "hermes"
    hermes.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("HERMES_HOME", str(hermes))
    workspace = home / "project"
    workspace.mkdir()
    (workspace / "index.html").write_text(
        '<!doctype html><meta name="viewport" content="width=device-width">'
        '<canvas width="900" height="500"></canvas><script src="app.js"></script>'
    )
    (workspace / "app.js").write_text("console.log('preview');")
    (workspace / "style.css").write_text("body { background: #101418; }")
    (workspace / "notes.txt").write_text("plain notes")
    (workspace / "doc.pdf").write_bytes(b"%PDF-1.4 preview")
    (workspace / ".git").mkdir()
    (workspace / ".git" / "config").write_text("[core]\n")
    (workspace / ".env").write_text("TOKEN=secret\n")
    (workspace / ".ssh").mkdir()
    (workspace / ".ssh" / "id_rsa").write_text("private key\n")
    outside = tmp_path / "outside.txt"
    outside.write_text("OUTSIDE_SECRET_MARKER")
    (workspace / "link_out.txt").symlink_to(outside)
    (workspace / "link_in.html").symlink_to("index.html")
    store = pm.PreviewMountStore()
    config = _config()
    return SimpleNamespace(store=store, config=config, workspace=workspace, home=home,
                           hermes=hermes, outside=outside, tmp_path=tmp_path)


def _mint(env, entry: str = "index.html", *, root: Path | None = None, single: bool = False,
          homes: tuple[Path, ...] = (), cookie: bool = False, generation: str | None = None,
          store: pm.PreviewMountStore | None = None, ttl: int = pm.IDLE_TTL_SECONDS,
          entry_hints: dict | None = None) -> pm.PreviewMount:
    root = root or env.workspace
    target_store = store if store is not None else env.store
    mount, _created = target_store.get_or_mint(
        root=root, entry_rel_path=entry, single_file_only=single,
        mime_type=pm.preview_mime_type(entry),
        authority=FileAuthority(target=root, homes=homes), entry_hints=entry_hints or {},
        cookie_authenticated=cookie, generation=generation, profile_key="",
    )
    if ttl != pm.IDLE_TTL_SECONDS:
        mount.idle_ttl_seconds = ttl
    return mount


def _gate_for(env, config: pm.PreviewOriginConfig | None = None, store=None):
    inner = _Inner()
    gate = pm.PreviewOriginHostGate(
        inner, config=config or env.config, store=store if store is not None else env.store,
    )
    return gate, inner


# ── config resolution / validation ──────────────────────────────────────────


def test_resolve_preview_config_reads_defaults_and_valid_values():
    default = pm.resolve_preview_origin_config({"webapp": {}})
    assert default.configured is False and default.mode == "subdomain"
    resolved = pm.resolve_preview_origin_config({
        "webapp": {
            "preview_origin_domain": DOMAIN,
            "preview_origin_mode": "path",
            "public_url": PUBLIC,
            "preview_frame_ancestors": ["https://hermes.example.test"],
            "preview_csp_extra_sources": ["https://cdn.assets-provider.test"],
        }
    })
    assert resolved.configured and resolved.mode == "path"
    assert resolved.frame_ancestors == ("https://hermes.example.test",)
    default_ancestors = pm.resolve_preview_origin_config({
        "webapp": {"preview_origin_domain": DOMAIN, "public_url": PUBLIC},
    })
    assert default_ancestors.frame_ancestors == (PUBLIC,)
    assert resolved.csp_extra_sources == ("https://cdn.assets-provider.test",)
    assert "https://cdn.assets-provider.test" in pm.build_preview_csp(resolved)


@pytest.mark.parametrize("domain", ["https://preview.example.test", "preview.example.test:443",
                                    "preview.example.test/path", "bad host", "localhost"])
def test_resolve_preview_config_rejects_malformed_domain(domain):
    with pytest.raises(ValueError):
        pm.resolve_preview_origin_config({"webapp": {"preview_origin_domain": domain, "public_url": PUBLIC}})


def test_resolve_preview_config_rejects_bad_mode_and_trusted_preview_hosts():
    with pytest.raises(ValueError):
        pm.resolve_preview_origin_config({"webapp": {"preview_origin_domain": DOMAIN, "preview_origin_mode": "weird"}})
    for trusted in ({DOMAIN}, {f"sub.{DOMAIN}"}):
        with pytest.raises(ValueError):
            pm.resolve_preview_origin_config(
                {"webapp": {"preview_origin_domain": DOMAIN, "public_url": PUBLIC}},
                trusted_public_hosts=frozenset(trusted),
            )


@pytest.mark.parametrize("ancestor", [
    "http://hermes.example.test", "https://hermes.example.test; default-src *", "https://*.example.test",
    "https://hermes.example.test/path", "https://hermes.example.test?a=1", "https://user@hermes.example.test",
    "https://hermes.example.test\r\nX: y", "https://hermes.example.test\"", "https://hermes.example.test space",
])
def test_frame_ancestors_are_strict_https_origins(ancestor):
    with pytest.raises(ValueError):
        pm.resolve_preview_origin_config({
            "webapp": {"preview_origin_domain": DOMAIN, "public_url": PUBLIC,
                       "preview_frame_ancestors": [ancestor]},
        })


@pytest.mark.parametrize("extra", [
    "http://cdn.assets-provider.test", "https://cdn.assets-provider.test/path",
    "https://*.assets-provider.test", "https://cdn.assets-provider.test; script-src *",
    "https://localhost", "https://app.localhost", "https://printer.local",
    "https://127.0.0.1", "https://10.1.2.3", "https://172.16.0.5", "https://192.168.1.5",
    "https://100.64.0.1", "https://100.127.255.254", "https://[::ffff:10.0.0.1]",
    "https://[fc00::1]", "https://[fe80::1]", "https://169.254.1.1",
    "https://cdn.example.test", "https://sibling.name.example.test",
])
def test_csp_extra_sources_reject_private_loopback_and_same_site(extra):
    with pytest.raises(ValueError):
        pm.resolve_preview_origin_config({
            "webapp": {"preview_origin_domain": DOMAIN, "public_url": PUBLIC,
                       "preview_frame_ancestors": [ANCESTOR],
                       "preview_csp_extra_sources": [extra]},
        })


def test_csp_extra_sources_reject_overlap_with_frame_ancestor_host():
    with pytest.raises(ValueError):
        pm.resolve_preview_origin_config({
            "webapp": {
                "preview_origin_domain": DOMAIN,
                "public_url": "https://portal.example.test",
                "preview_frame_ancestors": ["https://console.other-site.test"],
                "preview_csp_extra_sources": ["https://cdn.other-site.test"],
            },
        })


def test_csp_extra_sources_reject_overlap_with_preview_domain_site():
    with pytest.raises(ValueError):
        pm.resolve_preview_origin_config({
            "webapp": {
                "preview_origin_domain": "preview.zone-a.test",
                "public_url": "https://portal.zone-b.test",
                "preview_frame_ancestors": ["https://portal.zone-b.test"],
                "preview_csp_extra_sources": ["https://cdn.zone-a.test"],
            },
        })


def test_unconditional_https_root_path_and_empty_prefix_gate():
    config = _config()
    assert pm.preview_origin_request_is_safe(config, None) is True
    http_config = _config(public_url="http://hermes.example.test")
    assert pm.preview_origin_request_is_safe(http_config, None) is False
    path_config = _config(public_url="https://hermes.example.test/hermes")
    assert pm.preview_origin_request_is_safe(path_config, None) is False

    def request(scheme="https", prefix=""):
        headers = (("x-forwarded-prefix", prefix),) if prefix else ()
        return Request(_http_scope("/", "hermes.example.test", scheme=scheme, headers=headers))

    assert pm.preview_origin_request_is_safe(config, request("https")) is True
    assert pm.preview_origin_request_is_safe(config, request("http")) is False
    assert pm.preview_origin_request_is_safe(config, request("https", "/hermes")) is False


def test_csp_builders_html_and_pdf():
    config = _config()
    html_csp = pm.build_preview_csp(config)
    assert "connect-src 'self' data: blob:" in html_csp
    assert f"frame-ancestors {ANCESTOR}" in html_csp
    assert "object-src 'none'" in html_csp
    pdf_csp = pm.build_preview_csp(config, pdf=True)
    assert pdf_csp == f"default-src 'none'; object-src 'self'; frame-ancestors {ANCESTOR}"


# ── path / root helpers ─────────────────────────────────────────────────────


@pytest.mark.parametrize("path,expected", [
    (".git/config", True), ("repo/.GIT/HEAD", True), ("a/.hg/hgrc", True), ("a/.SVN/wc.db", True),
    ("demos/canvas.html", False), (".gitignore", False), (".github/workflows/x.yml", False),
])
def test_is_vcs_metadata_path(path, expected):
    assert pm.is_vcs_metadata_path(path) is expected
    assert pm.is_vcs_metadata_path(PurePosixPath(path)) is expected


def test_ancestor_safe_mount_root_floor(env):
    project = env.workspace
    demo = project / "demos"
    demo.mkdir()
    target = demo / "canvas.html"
    target.write_text("<html></html>")
    root, single = pm.resolve_mount_root(target, str(project))
    assert root == project.resolve() and single is False
    assert pm.is_forbidden_mount_root(Path("/")) is True
    assert pm.is_forbidden_mount_root(Path("/tmp")) is True
    assert pm.is_forbidden_mount_root(env.home.resolve()) is True
    assert pm.is_forbidden_mount_root(env.home.resolve().parent) is True
    # directly in a protected home clamps to single_file_only
    direct = env.home / "loose.html"
    direct.write_text("<html></html>")
    root, single = pm.resolve_mount_root(direct)
    assert root == env.home.resolve() and single is True
    # broad root target clamps too
    broad = env.tmp_path / "loose2.html"
    broad.write_text("<html></html>")
    _, single = pm.resolve_mount_root(broad)
    assert single is True


def test_mount_root_rejects_git_root_that_is_ancestor_of_home(env):
    # The fixture tmp_path is an ancestor of HOME; a git root there must be refused.
    (env.tmp_path / ".git").mkdir(exist_ok=True)
    nested = env.workspace / "demos"
    nested.mkdir()
    target = nested / "canvas.html"
    target.write_text("<html></html>")
    root, single = pm.resolve_mount_root(target, str(env.workspace))
    assert root == env.workspace.resolve() and single is False


def test_extract_html_entry_hints(tmp_path):
    html_file = tmp_path / "page.html"
    html_file.write_text(
        '<meta NAME="viewport" content="width=device-width"><canvas width="640" height="480"></canvas>'
        '<canvas width="900" height="500"></canvas>'
    )
    hints = pm.extract_html_entry_hints(html_file)
    assert hints == {"has_viewport_meta": True, "declared_canvas_width": 900, "declared_canvas_height": 500}
    assert pm.extract_html_entry_hints(tmp_path / "x.txt") == {}
    assert pm.extract_html_entry_hints(tmp_path / "missing.html")["has_viewport_meta"] is False


# ── mount store lifecycle ───────────────────────────────────────────────────


def test_mount_store_reuses_key_and_refreshes_idle_ttl(env, monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(pm.time, "monotonic", lambda: clock[0])
    store = pm.PreviewMountStore(idle_ttl_seconds=100)
    first = _mint(env, store=store, ttl=100)
    again, created = store.get_or_mint(
        root=env.workspace, entry_rel_path="index.html", single_file_only=False,
        mime_type="text/html", authority=FileAuthority(target=env.workspace, homes=()),
    )
    assert created is False and again.mount_id == first.mount_id
    clock[0] = 1080.0
    assert store.get(first.mount_id) is not None
    clock[0] = 1150.0  # 70s after access, still inside 100s idle TTL
    assert store.get(first.mount_id) is not None
    clock[0] = 1300.0  # 150s after last access -> expired
    assert store.get(first.mount_id) is None
    assert store.was_expired(first.mount_id) is True


def test_mount_store_reuse_key_includes_profile_homes_generation_cookie_and_epoch(env):
    store = env.store
    base = dict(root=env.workspace, entry_rel_path="index.html", single_file_only=False,
                mime_type="text/html", entry_hints={})
    home_a = env.home / "a"
    home_a.mkdir()
    authority_a = FileAuthority(target=env.workspace, homes=(home_a,))
    m1, _ = store.get_or_mint(**base, authority=authority_a, profile_key="p1")
    m2, created2 = store.get_or_mint(**base, authority=authority_a, profile_key="p2")
    assert created2 is True and m2.mount_id != m1.mount_id
    m3, created3 = store.get_or_mint(**base, authority=authority_a, profile_key="p1", generation="g1")
    assert created3 is True and m3.mount_id not in {m1.mount_id, m2.mount_id}
    m4, created4 = store.get_or_mint(**base, authority=authority_a, profile_key="p1", generation="g1",
                                     cookie_authenticated=True)
    assert created4 is True and m4.mount_id != m3.mount_id
    store.revoke_all_cookie_mounts()
    m5, created5 = store.get_or_mint(**base, authority=authority_a, profile_key="p1", generation="g1",
                                     cookie_authenticated=True)
    assert created5 is True and m5.mount_id != m4.mount_id


def test_mount_store_lru_cap_and_revoke_tombstones(env):
    store = pm.PreviewMountStore(max_mounts=2, max_tombstones=4)
    mounts = []
    for index in range(3):
        m, _ = store.get_or_mint(
            root=env.workspace, entry_rel_path=f"f{index}.txt", single_file_only=False,
            mime_type="text/plain", authority=FileAuthority(target=env.workspace, homes=()),
        )
        mounts.append(m)
    assert len(store) == 2
    assert store.get(mounts[0].mount_id) is None and store.was_expired(mounts[0].mount_id)
    assert store.revoke(mounts[1].mount_id) is True
    assert store.revoke(mounts[1].mount_id) is False
    assert store.get(mounts[1].mount_id) is None and store.was_expired(mounts[1].mount_id)


def test_revoke_replaced_only_drops_generation_bound_mounts(env, monkeypatch):
    monkeypatch.setattr(web_server, "_SESSION_TOKEN", "a" * 43)
    generation = browser_credential.generation()
    store = env.store
    bound = _mint(env, entry="index.html", store=store, generation=generation)
    unbound = _mint(env, entry="notes.txt", store=store, generation=None)
    monkeypatch.setattr(web_server, "_SESSION_TOKEN", "b" * 43)
    assert store.revoke_replaced() == 1
    assert store.get(bound.mount_id) is None and store.was_expired(bound.mount_id)
    assert store.get(unbound.mount_id) is not None


def test_mount_store_get_marks_stale_generation_expired(env, monkeypatch):
    monkeypatch.setattr(web_server, "_SESSION_TOKEN", "a" * 43)
    store = env.store
    mount = _mint(env, entry="index.html", store=store, generation=browser_credential.generation())
    monkeypatch.setattr(web_server, "_SESSION_TOKEN", "b" * 43)
    assert store.get(mount.mount_id) is None
    assert store.was_expired(mount.mount_id)


def test_native_binding_survives_browser_sign_out(env, monkeypatch):
    webapp_sign_in._reset_for_tests()
    store = env.store
    try:
        request = SimpleNamespace(
            app=SimpleNamespace(state=SimpleNamespace(
                ui_surface="webapp", auth_required=True, webapp_home=None,
            )),
        )
        session = SimpleNamespace(access_token="access-token", refresh_token="refresh-token",
                                  expires_at=0)
        login, _ = webapp_sign_in.gave_native_app(request, session)
        assert login.startswith("native:")
        mount = _mint(env, entry="index.html", store=store, generation=login)
        monkeypatch.setattr(web_server, "_SESSION_TOKEN", "a" * 43)
        browser_credential.rotate("b" * 43)
        assert store.revoke_replaced() == 0
        assert store.get(mount.mount_id) is not None
        webapp_sign_in.revoke_native(request, login, session.access_token, session.refresh_token)
        assert store.revoke_replaced() == 1
        assert store.get(mount.mount_id) is None and store.was_expired(mount.mount_id)
    finally:
        webapp_sign_in._reset_for_tests()


def test_browser_credential_rotation_runs_preview_mounts_revoker(env, monkeypatch):
    store = pm.PREVIEW_MOUNTS
    store.clear()
    try:
        monkeypatch.setattr(web_server, "_SESSION_TOKEN", "a" * 43)
        mount, _ = store.get_or_mint(
            root=env.workspace, entry_rel_path="index.html", single_file_only=False,
            mime_type="text/html", authority=FileAuthority(target=env.workspace, homes=()),
            generation=browser_credential.generation(),
        )
        result = browser_credential.rotate("b" * 43)
        assert "preview mounts" in result and result["preview mounts"] >= 1
        assert store.get(mount.mount_id) is None and store.was_expired(mount.mount_id)
    finally:
        store.clear()


# ── host gate: parsing and classification ───────────────────────────────────


@pytest.mark.parametrize("host", ["[::1]:9120", "127.0.0.1:9120", "hermes.example.test", "localhost"])
def test_main_hosts_including_valid_ipv6_pass_through(env, host):
    gate, inner = _gate_for(env)
    status, _headers, body = _request(gate, _http_scope("/api/status", host))
    assert status == 200 and body == b"inner"
    assert len(inner.calls) == 1


def test_duplicate_and_malformed_host_headers_are_rejected(env):
    gate, inner = _gate_for(env)
    cases = [
        _http_scope("/", "hermes.example.test", host_headers=("hermes.example.test", "evil.example.test")),
        _http_scope("/", "hermes.example.test", host_headers=()),
        _http_scope("/", "[::1"),
        _http_scope("/", f"{'a' * 32}.{DOMAIN}:abc"),
        _http_scope("/", f"{'a' * 32}.{DOMAIN}:0"),
        _http_scope("/", f"{'a' * 32}.{DOMAIN}:65536"),
        _http_scope("/", f"{'a' * 32}.{DOMAIN}:"),
        _http_scope("/", "bad host"),
    ]
    for scope in cases:
        status, _headers, _body = _request(gate, scope)
        assert status == 400
    assert inner.calls == []


def test_preview_host_label_validation_and_trailing_dot(env):
    gate, _inner = _gate_for(env)
    mount = _mint(env)
    host = f"{mount.mount_id}.{DOMAIN}"
    assert _request(gate, _http_scope("/index.html", f"{host}."))[0] == 400
    assert _request(gate, _http_scope("/index.html", f"{DOMAIN}."))[0] == 400
    assert _request(gate, _http_scope("/index.html", f"{mount.mount_id.upper()}.{DOMAIN}"))[0] == 400
    assert _request(gate, _http_scope("/index.html", f"a.{mount.mount_id}.{DOMAIN}"))[0] == 400
    assert _request(gate, _http_scope("/index.html", f"not-a-mount.{DOMAIN}"))[0] == 400
    assert _request(gate, _http_scope("/index.html", f"{'f' * 32}.{DOMAIN}"))[0] == 404
    assert _request(gate, _http_scope("/index.html", DOMAIN))[0] == 404


def test_path_mode_routes_and_validation(env):
    config = _config(mode="path")
    store = pm.PreviewMountStore()
    mount = _mint(env, store=store)
    gate, inner = _gate_for(env, config=config, store=store)
    status, headers, body = _request(gate, _http_scope(f"/m/{mount.mount_id}/index.html", DOMAIN))
    assert status == 200 and b"<canvas" in body and headers["content-type"] == "text/html; charset=utf-8"
    assert _request(gate, _http_scope(f"/m/{mount.mount_id.upper()}/index.html", DOMAIN))[0] == 400
    assert _request(gate, _http_scope("/", DOMAIN))[0] == 404
    assert _request(gate, _http_scope("/other", DOMAIN))[0] == 404
    assert _request(gate, _http_scope(f"/m/{mount.mount_id}", DOMAIN))[0] == 200
    assert _request(gate, _http_scope(f"/m/{mount.mount_id}/index.html", f"x.{DOMAIN}"))[0] == 404
    assert inner.calls == []


def test_preview_path_traversal_and_raw_encoding_rejected(env):
    gate, _inner = _gate_for(env)
    mount = _mint(env)
    host = f"{mount.mount_id}.{DOMAIN}"
    assert _request(gate, _http_scope("/../outside.txt", host))[0] == 400
    assert _request(gate, _http_scope("/a\\b.html", host))[0] == 400
    assert _request(gate, _http_scope("/a\x00b.html", host))[0] == 400
    assert _request(gate, _http_scope("/demos/x.html", host, raw_path=b"/demos%2fx.html"))[0] == 400
    assert _request(gate, _http_scope("/demos/x.html", host, raw_path=b"/demos%5Cx.html"))[0] == 400


def test_preview_host_only_allows_get_and_head(env):
    gate, _inner = _gate_for(env)
    mount = _mint(env)
    host = f"{mount.mount_id}.{DOMAIN}"
    status, headers, _body = _request(gate, _http_scope("/index.html", host, method="POST"))
    assert status == 405 and headers["allow"] == "GET, HEAD"
    status, headers, body = _request(gate, _http_scope("/index.html", host, method="HEAD"))
    assert status == 200 and headers["content-length"] == str((env.workspace / "index.html").stat().st_size)
    assert body == b""


# ── host gate: serving / security boundaries ────────────────────────────────


def test_serves_files_mime_headers_and_is_cookie_blind(env):
    gate, _inner = _gate_for(env)
    mount = _mint(env)
    host = f"{mount.mount_id}.{DOMAIN}"
    status, headers, body = _request(gate, _http_scope("/index.html", host,
                                                        headers=(("Cookie", "hermes_session_at=secret"),)))
    assert status == 200 and b"<canvas" in body
    assert headers["content-type"] == "text/html; charset=utf-8"
    assert headers["content-disposition"] == "inline"
    assert headers["x-content-type-options"] == "nosniff"
    assert headers["referrer-policy"] == "no-referrer"
    assert headers["cache-control"] == "no-store"
    assert "set-cookie" not in headers
    assert "connect-src 'self' data: blob:" in headers["content-security-policy"]
    for path, expected in (("/app.js", "text/javascript; charset=utf-8"),
                           ("/style.css", "text/css; charset=utf-8"),
                           ("/notes.txt", "text/plain; charset=utf-8")):
        status, headers, _body = _request(gate, _http_scope(path, host))
        assert status == 200 and headers["content-type"] == expected
    plain_status, plain_headers, plain_body = _request(gate, _http_scope("/index.html", host))
    assert plain_status == 200 and plain_body == body
    assert plain_headers["content-security-policy"] == pm.build_preview_csp(env.config)


def test_pdf_gets_dedicated_csp_and_html_serves_large_files_without_cap(env):
    gate, _inner = _gate_for(env)
    mount = _mint(env, entry="doc.pdf")
    host = f"{mount.mount_id}.{DOMAIN}"
    status, headers, body = _request(gate, _http_scope("/doc.pdf", host))
    assert status == 200 and body.startswith(b"%PDF")
    assert headers["content-type"] == "application/pdf"
    assert headers["content-security-policy"] == (
        f"default-src 'none'; object-src 'self'; frame-ancestors {ANCESTOR}"
    )
    large = env.workspace / "big.txt"
    large.write_bytes(b"x" * (2 * 1024 * 1024))
    status, _headers, body = _request(gate, _http_scope("/big.txt", host))
    assert status == 200 and len(body) == 2 * 1024 * 1024


def test_vcs_metadata_sensitive_and_symlink_escape_are_forbidden(env):
    gate, inner = _gate_for(env)
    mount = _mint(env)
    host = f"{mount.mount_id}.{DOMAIN}"
    for path in ("/.git/config", "/.GIT/HEAD"):
        assert _request(gate, _http_scope(path, host))[0] == 403
    for path in ("/api/sessions", "/login"):
        assert _request(gate, _http_scope(path, host))[0] == 404
    assert inner.calls == []
    for path in ("/.env", "/.ssh/id_rsa", "/link_out.txt", "/link_in.html"):
        expected = 403 if path != "/link_in.html" else 200
        assert _request(gate, _http_scope(path, host))[0] == expected
    (env.workspace / ".hg").mkdir()
    (env.workspace / ".hg" / "hgrc").write_text("[ui]\n")
    (env.workspace / ".svn").mkdir()
    (env.workspace / ".svn" / "wc.db").write_text("db")
    assert _request(gate, _http_scope("/.hg/hgrc", host))[0] == 403
    assert _request(gate, _http_scope("/.svn/wc.db", host))[0] == 403


def test_mounted_workspace_api_files_serve_without_touching_inner(env):
    (env.workspace / "api").mkdir()
    (env.workspace / "api" / "mock.json").write_text('{"ok": true}')
    gate, inner = _gate_for(env)
    mount = _mint(env)
    host = f"{mount.mount_id}.{DOMAIN}"
    status, headers, body = _request(gate, _http_scope("/api/mock.json", host))
    assert status == 200 and body == b'{"ok": true}'
    assert headers["content-type"] == "application/json"
    assert inner.calls == []


def test_directory_missing_asset_and_live_sqlite_responses(env):
    gate, _inner = _gate_for(env)
    mount = _mint(env)
    host = f"{mount.mount_id}.{DOMAIN}"
    (env.workspace / "subdir").mkdir()
    assert _request(gate, _http_scope("/subdir", host))[0] == 404
    assert _request(gate, _http_scope("/missing.txt", host))[0] == 404
    db_path = env.workspace / "live.sqlite"
    conn = sqlite3.connect(db_path)
    try:
        from hermes_cli.sqlite_safe_read import connect_tracked
        conn.close()
        conn = connect_tracked(db_path)
        conn.execute("CREATE TABLE t (v TEXT)")
        conn.commit()
        assert _request(gate, _http_scope("/live.sqlite", host))[0] == 409
    finally:
        conn.close()


def test_single_file_only_mount_serves_entry_and_hides_siblings(env):
    (env.home / "notes.txt").write_text("plain notes")
    (env.home / "sibling.txt").write_text("sibling")
    mount = _mint(env, entry="notes.txt", single=True, root=env.home)
    gate, _inner = _gate_for(env)
    host = f"{mount.mount_id}.{DOMAIN}"
    assert _request(gate, _http_scope("/notes.txt", host))[0] == 200
    assert _request(gate, _http_scope("/sibling.txt", host))[0] == 404
    assert _request(gate, _http_scope("/", host))[0] == 200


def test_revoked_and_expired_mounts_return_friendly_410_html(env):
    gate, _inner = _gate_for(env)
    mount = _mint(env)
    host = f"{mount.mount_id}.{DOMAIN}"
    env.store.revoke(mount.mount_id)
    status, headers, body = _request(gate, _http_scope("/index.html", host))
    assert status == 410
    assert headers["content-type"] == "text/html; charset=utf-8"
    assert headers["cache-control"] == "no-store"
    text = body.decode("utf-8")
    assert "Preview expired — reopen from Hermes" in text
    assert "Reopen preview" in text and 'href="https://hermes.example.test"' in text
    assert "min-height: 44px" in text and "<script" not in text
    assert f"frame-ancestors {ANCESTOR}" in headers["content-security-policy"]
    assert _request(gate, _http_scope("/index.html", f"{'e' * 32}.{DOMAIN}"))[0] == 404


def test_deleted_named_profile_invalidates_mount(env, tmp_path, monkeypatch):
    root = tmp_path / "profile-root"
    hermes_home = root / ".hermes"
    profile_home = hermes_home / "profiles" / "work"
    workspace = profile_home / "demo"
    workspace.mkdir(parents=True)
    monkeypatch.setenv("HERMES_HOME", str(hermes_home))
    (workspace / "index.html").write_text("<html>profile</html>")
    authority = FileAuthority(target=workspace, homes=(profile_home,))
    mount, _ = env.store.get_or_mint(
        root=workspace, entry_rel_path="index.html", single_file_only=False,
        mime_type="text/html", authority=authority,
    )
    gate, _inner = _gate_for(env)
    host = f"{mount.mount_id}.{DOMAIN}"
    assert _request(gate, _http_scope("/index.html", host))[0] == 200
    shutil.rmtree(profile_home)
    assert _request(gate, _http_scope("/index.html", host))[0] == 410


def test_websocket_on_preview_host_closes_pre_accept_1008(env):
    gate, inner = _gate_for(env)
    mount = _mint(env)
    host = f"{mount.mount_id}.{DOMAIN}"
    sent = asyncio.run(_run_asgi(gate, _ws_scope("/index.html", host)))
    assert sent == [{"type": "websocket.close", "code": 1008}]
    assert inner.calls == []
    asyncio.run(_run_asgi(gate, _ws_scope("/api/ws", "hermes.example.test")))
    assert inner.calls and inner.calls[-1]["type"] == "websocket"


def test_is_preview_origin_scope_recognizes_hosts_and_malformed_duplicates():
    state = SimpleNamespace(preview_origin_config=_config())
    assert pm.is_preview_origin_scope(_ws_scope("/api/ws", f"{'a' * 32}.{DOMAIN}"), state) is True
    assert pm.is_preview_origin_scope(_ws_scope("/api/ws", f"{'a' * 32}.{DOMAIN}."), state) is True
    assert pm.is_preview_origin_scope(_ws_scope("/api/ws", "hermes.example.test"), state) is False
    assert pm.is_preview_origin_scope(_http_scope("/", DOMAIN), state) is True
    assert pm.is_preview_origin_scope(_http_scope("/", "x", host_headers=("hermes.example.test", f"{'a'*32}.{DOMAIN}")), state) is True
    assert pm.is_preview_origin_scope(_ws_scope("/api/ws", "[::1]:9120"), state) is False
    assert pm.is_preview_origin_scope(_ws_scope("/api/ws", "hermes.example.test"), SimpleNamespace()) is False
    assert pm.is_preview_origin_scope(
        _http_scope("/", f"{'a' * 32}.{DOMAIN}:80:90"), state,
    ) is True


def test_gateway_runtime_api_rejects_preview_websocket_before_accounting():
    from gateway.run_api import GatewayRuntimeAPI

    store = pm.PREVIEW_MOUNTS
    store.clear()
    try:
        config = _config()
        state = SimpleNamespace(preview_origin_config=config)
        web_app = SimpleNamespace(state=state)
        runner = SimpleNamespace(_live_websockets=0, session_runtime_descriptor={"state": "ready"}, _draining=False)
        inner_calls = []

        async def inner_app(scope, receive, send):
            inner_calls.append(scope)
            await send({"type": "http.response.start", "status": 200, "headers": []})
            await send({"type": "http.response.body", "body": b"inner"})

        api = GatewayRuntimeAPI(inner_app, runner, web_app)
        sent = asyncio.run(_run_asgi(api, _ws_scope("/api/ws", f"{'a' * 32}.{DOMAIN}")))
        assert sent == [{"type": "websocket.close", "code": 1008}]
        assert runner._live_websockets == 0 and inner_calls == []
        http_sent = asyncio.run(_run_asgi(api, _http_scope("/index.html", f"{'a' * 32}.{DOMAIN}")))
        assert inner_calls and inner_calls[-1]["type"] == "http"
        status, _headers, body = _http_result(http_sent)
        assert status == 200 and body == b"inner"
    finally:
        store.clear()


def test_gateway_dashboard_mount_pre_mount_state_has_preview_config():
    from gateway.run_api import GatewayDashboardMount

    config = _config()
    state = SimpleNamespace(preview_origin_config=config, webapp=None)
    mount = GatewayDashboardMount(SimpleNamespace(), state)
    assert mount.state.preview_origin_config is config


# ── main-host API routes ────────────────────────────────────────────────────


@pytest.fixture
def api_client(env, monkeypatch):
    names = ("auth_required", "bound_host", "ui_surface", "preview_origin_config",
             "preview_mount_store", "trusted_public_hosts", "listener_public_url")
    saved = {name: getattr(web_server.app.state, name, _MISSING) for name in names}
    web_server.app.state.auth_required = False
    web_server.app.state.bound_host = None
    web_server.app.state.ui_surface = "webapp"
    web_server.app.state.preview_origin_config = env.config
    web_server.app.state.preview_mount_store = env.store
    web_server.app.state.trusted_public_hosts = frozenset({"hermes.example.test"})
    web_server.app.state.listener_public_url = PUBLIC
    client = TestClient(web_server.app, base_url=PUBLIC)
    client.headers[web_server._SESSION_HEADER_NAME] = web_server._SESSION_TOKEN
    monkeypatch.setenv("HERMES_HOME", str(env.hermes))
    try:
        yield client
    finally:
        client.close()
        for name, value in saved.items():
            if value is _MISSING:
                if hasattr(web_server.app.state, name):
                    delattr(web_server.app.state, name)
            else:
                setattr(web_server.app.state, name, value)


def test_post_mount_response_and_delete_revokes(api_client, env):
    target = env.workspace / "index.html"
    response = api_client.post("/api/preview/mounts", json={"path": str(target)})
    assert response.status_code == 200, response.text
    data = response.json()
    assert data["mode"] == "mount" and len(data["mount_id"]) == 32
    assert data["preview_url"] == f"https://{data['mount_id']}.{DOMAIN}/index.html"
    assert data["preview_origin"] == f"https://{data['mount_id']}.{DOMAIN}"
    assert data["entry_rel_path"] == "index.html"
    assert data["single_file_only"] is False and data["mime_type"] == "text/html"
    assert data["idle_ttl_seconds"] == pm.IDLE_TTL_SECONDS
    assert data["entry_hints"]["declared_canvas_width"] == 900
    assert data["entry_hints"]["has_viewport_meta"] is True
    mount = env.store.get(data["mount_id"])
    assert mount.generation == browser_credential.generation_of(web_server._SESSION_TOKEN)
    preview_client = TestClient(web_server.app, base_url=data["preview_origin"])
    try:
        served = preview_client.get("/index.html")
        assert served.status_code == 200 and b"<canvas" in served.content
    finally:
        preview_client.close()
    revoked = api_client.delete(f"/api/preview/mounts/{data['mount_id']}")
    assert revoked.status_code == 200 and revoked.json() == {"revoked": True}
    assert env.store.was_expired(data["mount_id"])
    again = api_client.delete(f"/api/preview/mounts/{data['mount_id']}")
    assert again.status_code == 200 and again.json() == {"revoked": False}
    assert api_client.delete("/api/preview/mounts/not-a-mount-id").status_code == 400


def test_post_mount_reuses_live_mount_and_requires_auth(api_client, env):
    target = env.workspace / "index.html"
    first = api_client.post("/api/preview/mounts", json={"path": str(target)}).json()
    second = api_client.post("/api/preview/mounts", json={"path": str(target)}).json()
    assert first["mount_id"] == second["mount_id"]
    saved = api_client.headers.pop(web_server._SESSION_HEADER_NAME)
    try:
        assert api_client.post("/api/preview/mounts", json={"path": str(target)}).status_code == 401
    finally:
        api_client.headers[web_server._SESSION_HEADER_NAME] = saved


def test_post_mount_fallback_modes(api_client, monkeypatch):
    unconfigured = pm.PreviewOriginConfig()
    web_server.app.state.preview_origin_config = unconfigured
    response = api_client.post("/api/preview/mounts", json={"path": "/tmp/x.html"})
    assert response.status_code == 200 and response.json() == {"mode": "fallback", "fallback_reason": "unconfigured"}

    unsafe = _config(public_url="http://hermes.example.test")
    web_server.app.state.preview_origin_config = unsafe
    response = api_client.post("/api/preview/mounts", json={"path": "/tmp/x.html"})
    assert response.json()["fallback_reason"] == "unsafe_scheme_or_prefix"

    web_server.app.state.preview_origin_config = _config()
    response = api_client.post("/api/preview/mounts", json={"path": "/tmp/x.html"},
                               headers={"X-Forwarded-Prefix": "/hermes"})
    assert response.json()["fallback_reason"] == "unsafe_scheme_or_prefix"

    monkeypatch.setattr("hermes_cli.web_routers.files._remote_fs_backend", lambda path, profile: object())
    response = api_client.post("/api/preview/mounts", json={"path": "/remote/y.html"})
    assert response.json() == {"mode": "fallback", "fallback_reason": "ssh_workspace"}


def test_post_mount_rejects_vcs_sensitive_and_invalid_paths(api_client, env):
    assert api_client.post("/api/preview/mounts", json={"path": str(env.workspace / ".git" / "config")}).status_code == 403
    assert api_client.post("/api/preview/mounts", json={"path": str(env.workspace / ".env")}).status_code == 403
    assert api_client.post("/api/preview/mounts", json={"path": ""}).status_code == 400
    assert api_client.post("/api/preview/mounts", json={"path": str(env.workspace / "missing.html")}).status_code == 404
    assert api_client.post("/api/preview/mounts", json={"path": str(env.workspace)}).status_code in {400, 404}


def test_post_mount_clamps_directly_in_protected_home_to_single_file(api_client, env):
    loose = env.home / "loose.html"
    loose.write_text("<html>loose</html>")
    response = api_client.post("/api/preview/mounts", json={"path": str(loose)})
    assert response.status_code == 200, response.text
    data = response.json()
    assert data["single_file_only"] is True and data["entry_rel_path"] == "loose.html"


def test_credential_binding_uses_gated_sign_in_and_cookie_flag(monkeypatch):
    class FakeRequest:
        state = SimpleNamespace(webapp_sign_in="gen-from-sign-in", session=SimpleNamespace(user_id="u"))
        app = SimpleNamespace(state=SimpleNamespace(ui_surface="webapp"))
        headers = {"cookie": "hermes_session_at=abc"}
        cookies = {"hermes_session_at": "abc"}

        @property
        def url(self):
            return SimpleNamespace(scheme="http")

    captured = {}

    def fake_read_cookies(request, gateway):
        captured["gateway"] = gateway
        return ("abc", None)

    monkeypatch.setattr("hermes_cli.dashboard_auth.cookies.read_session_cookies", fake_read_cookies)
    generation, cookie_authenticated = preview_routes._credential_binding(FakeRequest())
    assert generation == "gen-from-sign-in" and cookie_authenticated is True

    FakeRequest.state = SimpleNamespace(webapp_sign_in=None, session=None)
    monkeypatch.setattr("hermes_cli.web_server_file_tickets.session_token_of", lambda request: "loop-token")
    generation, cookie_authenticated = preview_routes._credential_binding(FakeRequest())
    assert generation == browser_credential.generation_of("loop-token")
    assert cookie_authenticated is False


def test_post_mount_rejects_in_flight_browser_credential_rotation(api_client, env, monkeypatch):
    target = env.workspace / "index.html"
    old_generation = browser_credential.generation()
    monkeypatch.setattr(web_server, "_SESSION_TOKEN", web_server._SESSION_TOKEN)
    original_owner = preview_routes._owner_home

    def racing_owner(profile):
        browser_credential.rotate("z" * 43)
        return original_owner(profile)

    monkeypatch.setattr(preview_routes, "_owner_home", racing_owner)
    monkeypatch.setattr(webapp_sign_in, "sign_in_of", lambda request: old_generation)
    response = api_client.post("/api/preview/mounts", json={"path": str(target)})
    assert response.status_code == 401 and response.json()["detail"] == "Signed out"
    assert len(env.store) == 0


def test_post_mount_rejects_in_flight_cookie_logout(api_client, env, monkeypatch):
    target = env.workspace / "index.html"
    generation = browser_credential.generation()
    original_owner = preview_routes._owner_home

    def racing_owner(profile):
        env.store.revoke_all_cookie_mounts()
        return original_owner(profile)

    monkeypatch.setattr(preview_routes, "_owner_home", racing_owner)
    monkeypatch.setattr(preview_routes, "_credential_binding", lambda request: (generation, True))
    response = api_client.post("/api/preview/mounts", json={"path": str(target)})
    assert response.status_code == 401 and response.json()["detail"] == "Signed out"
    assert env.store.logout_epoch == 1 and len(env.store) == 0


def test_logout_revokes_cookie_mounts_only_when_authenticated(env):
    store = pm.PREVIEW_MOUNTS
    store.clear()
    saved = {name: getattr(web_server.app.state, name, _MISSING)
             for name in ("auth_required", "bound_host", "ui_surface")}
    web_server.app.state.auth_required = False
    web_server.app.state.bound_host = None
    web_server.app.state.ui_surface = "dashboard"
    client = TestClient(web_server.app, base_url="http://127.0.0.1")
    try:
        cookie_mount, _ = store.get_or_mint(
            root=env.workspace, entry_rel_path="index.html", single_file_only=False,
            mime_type="text/html", authority=FileAuthority(target=env.workspace, homes=()),
            cookie_authenticated=True,
        )
        anonymous = client.post("/auth/logout", follow_redirects=False)
        assert anonymous.status_code == 302
        assert store.get(cookie_mount.mount_id) is not None
        signed_out = client.post("/auth/logout", cookies={"hermes_session_at": "token"},
                                 follow_redirects=False)
        assert signed_out.status_code == 302
        assert store.get(cookie_mount.mount_id) is None and store.was_expired(cookie_mount.mount_id)
    finally:
        client.close()
        for name, value in saved.items():
            if value is _MISSING:
                if hasattr(web_server.app.state, name):
                    delattr(web_server.app.state, name)
            else:
                setattr(web_server.app.state, name, value)
        store.clear()


def test_local_blob_route_is_in_refused_other_page_reads():
    assert "/api/git/local-blob" in _OTHER_PAGE_REFUSED_READS
