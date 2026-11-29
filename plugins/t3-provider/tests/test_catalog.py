"""Tests for T3 Code provider account status, live catalog discovery, and picker integration."""

from __future__ import annotations

import asyncio
import importlib
import importlib.util
import json
import sys
import time
from pathlib import Path
from typing import Any

_PLUGIN_DIR = Path(__file__).resolve().parents[1]


def _ensure_plugin_pkg(pkg_name: str = "t3_provider_catalog_test_pkg"):
    if pkg_name not in sys.modules:
        spec = importlib.util.spec_from_file_location(
            pkg_name,
            _PLUGIN_DIR / "__init__.py",
            submodule_search_locations=[str(_PLUGIN_DIR)],
        )
        assert spec is not None and spec.loader is not None
        mod = importlib.util.module_from_spec(spec)
        mod.__path__ = [str(_PLUGIN_DIR)]
        sys.modules[pkg_name] = mod
        spec.loader.exec_module(mod)
    return pkg_name


_PKG = _ensure_plugin_pkg()
t3_catalog = importlib.import_module(f"{_PKG}.catalog")
_t3_config = importlib.import_module(f"{_PKG}.config")
_t3_rpc = importlib.import_module(f"{_PKG}.rpc_client")
T3ClientTokenStore = _t3_config.T3ClientTokenStore
T3ProviderConfig = _t3_config.T3ProviderConfig
T3TokenRecord = _t3_config.T3TokenRecord
T3ConnectionError = _t3_rpc.T3ConnectionError


class _FakeRpcClient:
    def __init__(
        self,
        base_url: str,
        *,
        configs_by_url: dict[str, dict[str, Any]],
        peer_links: list[dict[str, Any]] | None = None,
        fail_urls: set[str] | None = None,
        **kwargs: Any,
    ) -> None:
        self.base_url = base_url
        self._configs = configs_by_url
        self._peer_links = list(peer_links or [])
        self._fail_urls = set(fail_urls or set())
        self.closed = False

    async def connect(self) -> None:
        if self.base_url in self._fail_urls:
            raise T3ConnectionError(f"unreachable: {self.base_url}")

    async def close(self) -> None:
        self.closed = True

    async def server_get_config(self, *, timeout: float | None = None) -> dict[str, Any]:
        return self._configs.get(self.base_url, {})

    async def peer_links_list(self, *, timeout: float | None = None) -> list[dict[str, Any]]:
        return list(self._peer_links)


def test_t3_account_status_unpaired_and_paired(monkeypatch, tmp_path):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setattr(
        t3_catalog,
        "_load_raw_config",
        lambda: {
            "t3_provider": {
                "primary_url": "http://127.0.0.1:3773",
                "local_host_alias": "primary",
                "hosts": {"peer-a": {"url": "https://t3-peer.example.internal"}},
            }
        },
    )

    # Unpaired before any tokens are written.
    unpaired = t3_catalog.t3_account_status()
    assert unpaired["logged_in"] is False
    assert unpaired["source"] is None

    # Pair primary and peer-a with 0600 tokens.
    store = T3ClientTokenStore(hermes_home=tmp_path)
    future_exp = time.time() + 3600
    store.save(
        "primary",
        T3TokenRecord(
            access_token="t3tok_supersecret_abcdef",
            expires_at=future_exp,
            environment_id="env-primary",
            base_url="http://127.0.0.1:3773",
        ),
    )
    store.save(
        "peer-a",
        T3TokenRecord(
            access_token="t3tok_peer_123456",
            expires_at=future_exp,
            environment_id="env-peer-a",
            base_url="https://t3-peer.example.internal",
        ),
    )

    paired = t3_catalog.t3_account_status()
    assert paired["logged_in"] is True
    assert paired["source"] == "t3_token_store"
    assert paired["source_label"] == "T3 Code (primary, peer-a)"
    assert paired["token_preview"] == "…abcdef"
    assert "supersecret" not in paired["token_preview"]
    assert paired["expires_at"] is not None

    # Expired primary token reports logged_in=False with actionable error.
    store.save(
        "primary",
        T3TokenRecord(
            access_token="t3tok_expired_999999",
            expires_at=time.time() - 60,
            environment_id="env-primary",
            base_url="http://127.0.0.1:3773",
        ),
    )
    expired = t3_catalog.t3_account_status()
    assert expired["logged_in"] is False
    assert "hermes t3 pair" in (expired.get("error") or "")


def test_extract_ready_t3_models_filters_and_orders():
    server_cfg = {
        "providers": [
            # Personal unmapped instance must NEVER appear.
            {
                "instanceId": "grok",
                "enabled": True,
                "status": "ready",
                "models": [{"slug": "grok-personal"}],
            },
            # Disabled or non-ready Hermes instances must be skipped.
            {
                "instanceId": "codex-hermes",
                "enabled": True,
                "status": "warning",
                "models": [{"slug": "gpt-warn"}],
            },
            {
                "instanceId": "antigravity-hermes",
                "enabled": False,
                "status": "ready",
                "models": [{"slug": "gemini-disabled"}],
            },
            # Ready Hermes instances appear in priority order (claude/grok before omp/opencode).
            {
                "instanceId": "opencode-hermes",
                "enabled": True,
                "status": "ready",
                "models": [{"slug": "openrouter/deepseek-v4.1-flash"}, {"slug": "bad model"}],
            },
            {
                "instanceId": "grok-hermes",
                "enabled": True,
                "status": "ready",
                "models": [{"slug": "grok-4.7"}, {"slug": "grok-4.7-build-fast"}, {"slug": "grok-4.7"}],
            },
            {
                "instanceId": "claude-hermes",
                "enabled": True,
                "status": "ready",
                "models": [{"slug": "claude-sonnet-5-5"}],
            },
        ]
    }
    instance_map = {
        "codex": "codex-hermes",
        "claude": "claude-hermes",
        "grok": "grok-hermes",
        "antigravity": "antigravity-hermes",
        "opencode": "opencode-hermes",
    }
    models = t3_catalog.extract_ready_t3_models("primary", server_cfg, instance_map)
    assert models == [
        "t3/primary/claude/claude-sonnet-5-5",
        "t3/primary/grok/grok-4.7",
        "t3/primary/grok/grok-4.7-build-fast",
        "t3/primary/opencode/openrouter/deepseek-v4.1-flash",
    ]


def test_collect_t3_models_async_combines_primary_and_peers(tmp_path):
    cfg = T3ProviderConfig.from_dict(
        {
            "primary_url": "http://127.0.0.1:3773",
            "local_host_alias": "primary",
            "hosts": {
                "peer-a": {"url": "https://t3-peer-a.example.internal"},
                "peer-down": {"url": "https://t3-peer-down.example.internal"},
            },
        }
    )
    store = T3ClientTokenStore(hermes_home=tmp_path)
    exp = time.time() + 3600
    for alias, url in (
        ("primary", "http://127.0.0.1:3773"),
        ("peer-a", "https://t3-peer-a.example.internal"),
        ("peer-down", "https://t3-peer-down.example.internal"),
    ):
        store.save(
            alias,
            T3TokenRecord(
                access_token=f"tok_{alias}_123456",
                expires_at=exp,
                environment_id=f"env-{alias}",
                base_url=url,
            ),
        )

    configs = {
        "http://127.0.0.1:3773": {
            "providers": [
                {
                    "instanceId": "grok-hermes",
                    "enabled": True,
                    "status": "ready",
                    "models": [{"slug": "grok-4.7"}],
                }
            ]
        },
        "https://t3-peer-a.example.internal": {
            "providers": [
                {
                    "instanceId": "codex-hermes",
                    "enabled": True,
                    "status": "ready",
                    "models": [{"slug": "gpt-5.6-sol"}],
                }
            ]
        },
    }

    def factory(url: str, **kwargs: Any) -> _FakeRpcClient:
        return _FakeRpcClient(
            url,
            configs_by_url=configs,
            fail_urls={"https://t3-peer-down.example.internal"},
            **kwargs,
        )

    models = asyncio.run(t3_catalog._collect_t3_models_async(cfg, store, client_factory=factory))
    assert models == [
        "t3/primary/grok/grok-4.7",
        "t3/peer-a/codex/gpt-5.6-sol",
    ]


def test_oauth_external_profile_appears_in_picker_and_oauth_card(monkeypatch, tmp_path):
    """Generic oauth_external ProviderProfile with account_status + picker_catalog surfaces in both pickers."""
    from hermes_cli.inventory import ConfigContext, build_model_options_payload
    from hermes_cli.model_switch_providers import list_authenticated_providers
    from hermes_cli.web_routers.oauth import _build_oauth_catalog, _resolve_provider_status
    from providers import register_provider, unregister_provider
    from providers.base import ProviderProfile

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    state = {"logged_in": True}

    def fake_status() -> dict[str, Any]:
        if not state["logged_in"]:
            return {"logged_in": False, "source": None}
        return {
            "logged_in": True,
            "source": "fake_t3_store",
            "source_label": "Fake T3 (primary)",
            "token_preview": "…123456",
            "expires_at": None,
            "has_refresh_token": False,
        }

    profile = ProviderProfile(
        name="fake-ext-oauth",
        api_mode="fake_delegated",
        display_name="Fake External OAuth",
        description="Test external OAuth delegated provider",
        env_vars=(),
        base_url="http://127.0.0.1:3773",
        auth_type="oauth_external",
        supports_model_listing=True,
        account_card={
            "name": "Fake External OAuth",
            "flow": "external",
            "cli_command": "hermes fake pair",
        },
        account_status=fake_status,
        picker_catalog=lambda force_refresh=False: ["fake/primary/codex/model-a"],
    )
    register_provider(profile)
    try:
        # 1. Accounts / OAuth providers card.
        cards = {row["id"]: row for row in _build_oauth_catalog()}
        assert "fake-ext-oauth" in cards
        assert cards["fake-ext-oauth"]["cli_command"] == "hermes fake pair"
        status = _resolve_provider_status("fake-ext-oauth", cards["fake-ext-oauth"].get("status_fn"))
        assert status["logged_in"] is True
        assert status["source_label"] == "Fake T3 (primary)"

        # 2. Authenticated picker rows & explicit_only model options.
        rows = list_authenticated_providers()
        by_slug = {r["slug"]: r for r in rows}
        assert "fake-ext-oauth" in by_slug
        assert by_slug["fake-ext-oauth"]["models"] == ["fake/primary/codex/model-a"]

        ctx = ConfigContext(
            current_provider="",
            current_model="",
            current_base_url="",
            user_providers={},
            custom_providers=[],
            excluded_providers=[],
        )
        opts = build_model_options_payload(ctx, explicit_only=True, refresh=True)
        opt_slugs = {p["slug"]: p for p in opts["providers"]}
        assert "fake-ext-oauth" in opt_slugs
        assert opt_slugs["fake-ext-oauth"]["models"] == ["fake/primary/codex/model-a"]
        assert opt_slugs["fake-ext-oauth"].get("authenticated") is True

        # 3. Logged-out profile is excluded from authenticated rows.
        state["logged_in"] = False
        rows_logged_out = list_authenticated_providers()
        assert "fake-ext-oauth" not in {r["slug"] for r in rows_logged_out}
    finally:
        unregister_provider("fake-ext-oauth", expected=profile)
        # Remove test slug from CANONICAL_PROVIDERS if admitted during registration.
        import hermes_cli.models_catalog_static as mcs

        mcs.CANONICAL_PROVIDERS[:] = [p for p in mcs.CANONICAL_PROVIDERS if p.slug != "fake-ext-oauth"]
        mcs._canonical_slugs.discard("fake-ext-oauth")


def test_catalog_fingerprint_tracks_scope_and_carries_no_token(monkeypatch) -> None:
    """The picker-cache fingerprint moves exactly when the configured catalog scope moves."""
    base_cfg = {
        "primary_url": "http://127.0.0.1:3773",
        "local_host_alias": "primary",
        "hosts": {"peer-b": {"url": "https://peer-b.example.test", "environment_id": "env-b"}},
        "instance_map": {"codex": "codex-hermes", "omp": "omp-hermes"},
    }
    monkeypatch.setattr(t3_catalog, "_load_raw_config", lambda: {"t3_provider": base_cfg})
    baseline = t3_catalog.t3_catalog_fingerprint()
    assert json.loads(baseline)["primary_url"] == "http://127.0.0.1:3773"
    assert json.loads(baseline)["hosts"]["peer-b"]["environment_id"] == "env-b"

    # Stable across reads and across key order in the YAML mapping.
    reordered = dict(reversed(list(base_cfg.items())))
    monkeypatch.setattr(t3_catalog, "_load_raw_config", lambda: {"t3_provider": reordered})
    assert t3_catalog.t3_catalog_fingerprint() == baseline

    changed_cfgs = [
        # A host pointed at another URL, re-pinned to another environment, added, or removed.
        {**base_cfg, "hosts": {"peer-b": {"url": "https://peer-b2.example.test", "environment_id": "env-b"}}},
        {**base_cfg, "hosts": {"peer-b": {"url": "https://peer-b.example.test", "environment_id": "env-b2"}}},
        {**base_cfg, "hosts": {**base_cfg["hosts"], "peer-c": "https://peer-c.example.test"}},
        {**base_cfg, "hosts": {}},
        # An instance remap decides which harness models can appear at all.
        {**base_cfg, "instance_map": {"codex": "codex-other", "omp": "omp-hermes"}},
        {**base_cfg, "primary_url": "http://127.0.0.1:3999"},
        {**base_cfg, "local_host_alias": "here"},
    ]
    seen = {baseline}
    for changed in changed_cfgs:
        monkeypatch.setattr(t3_catalog, "_load_raw_config", lambda cfg=changed: {"t3_provider": cfg})
        fingerprint = t3_catalog.t3_catalog_fingerprint()
        assert fingerprint not in seen
        seen.add(fingerprint)

    # Never a secret: host environment ids and URLs only.
    assert "t3tok" not in baseline and "access_token" not in baseline


def test_credential_fingerprint_ignores_unrelated_logins_and_tracks_t3_scope(monkeypatch, tmp_path) -> None:
    """An unrelated provider's auth.json refresh must not invalidate the T3 model catalog.

    Regression: the generic fingerprint hashed auth.json, credentials.json and every vendor
    credential file, so any login refresh anywhere discarded the T3 picker cache.
    """
    import hermes_cli.models_catalog_static as mcs
    from hermes_cli import models as core_models
    from providers import register_provider, unregister_provider

    plugin = importlib.import_module(_PKG)
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setenv("HOME", str(tmp_path))
    cfg = {
        "primary_url": "http://127.0.0.1:3773",
        "local_host_alias": "primary",
        "hosts": {"peer-a": {"url": "https://peer-a.example.test", "environment_id": "env-a"}},
    }
    monkeypatch.setattr(t3_catalog, "_load_raw_config", lambda: {"t3_provider": cfg})

    slugs_before = {p.slug for p in mcs.CANONICAL_PROVIDERS}
    register_provider(plugin.T3_PROVIDER_PROFILE)
    try:
        assert plugin.T3_PROVIDER_PROFILE.catalog_fingerprint is t3_catalog.t3_catalog_fingerprint
        assert plugin.T3_PROVIDER_PROFILE.catalog_credential_files == ("plugin-data/t3-provider/tokens",)

        baseline = core_models._credential_fingerprint("t3")

        # Routine token rotation and pool-counter writes for OTHER providers touch every file the
        # generic branch hashes. None of them is this provider's catalog identity.
        for rel in ("auth.json", "credentials.json", ".codex/auth.json", ".claude/.credentials.json"):
            path = tmp_path / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(
                json.dumps({"credential_pool": {"other-provider": [{"access_token": "rotated-token-value"}]}}),
                encoding="utf-8",
            )
        assert core_models._credential_fingerprint("t3") == baseline

        # Pairing this provider's own host token does change it.
        store = T3ClientTokenStore(hermes_home=tmp_path)
        store.save(
            "primary",
            T3TokenRecord(
                access_token="t3tok-paired-one",
                expires_at=time.time() + 3600,
                environment_id="env-primary",
                base_url="http://127.0.0.1:3773",
            ),
        )
        after_pair = core_models._credential_fingerprint("t3")
        assert after_pair != baseline

        # Re-pairing rewrites that same file, which must invalidate again.
        store.save(
            "primary",
            T3TokenRecord(
                access_token="t3tok-paired-two",
                expires_at=time.time() + 7200,
                environment_id="env-primary",
                base_url="http://127.0.0.1:3773",
            ),
        )
        after_repair = core_models._credential_fingerprint("t3")
        assert after_repair not in {baseline, after_pair}

        # A catalog-scope change (a newly configured host) also invalidates.
        monkeypatch.setattr(
            t3_catalog,
            "_load_raw_config",
            lambda: {
                "t3_provider": {
                    **cfg,
                    "hosts": {**cfg["hosts"], "peer-b": "https://peer-b.example.test"},
                }
            },
        )
        assert core_models._credential_fingerprint("t3") not in {baseline, after_pair, after_repair}

        # Token values never reach the config fingerprint.
        rendered = t3_catalog.t3_catalog_fingerprint()
        assert "t3tok-paired-one" not in rendered and "t3tok-paired-two" not in rendered
    finally:
        unregister_provider("t3", expected=plugin.T3_PROVIDER_PROFILE)
        # Registration admits an unknown provider to the canonical table; drop the test's row again.
        mcs.CANONICAL_PROVIDERS[:] = [p for p in mcs.CANONICAL_PROVIDERS if p.slug in slugs_before]
        mcs._canonical_slugs.intersection_update(slugs_before)


def test_run_coro_bounded_enforces_hard_deadline_on_cancellation_resistant_work():
    """Both sync and active-loop callers return promptly even when a worker ignores cancellation."""
    import threading

    release = threading.Event()

    async def _uninterruptible_block() -> None:
        # Blocking wait inside the coroutine cannot be interrupted by asyncio task cancellation.
        release.wait(timeout=10.0)

    try:
        # 1. No-running-loop path.
        started = time.monotonic()
        try:
            t3_catalog._run_coro_bounded(_uninterruptible_block(), timeout_s=0.1)
            raise AssertionError("expected TimeoutError")
        except TimeoutError:
            pass
        assert time.monotonic() - started < 1.5

        # 2. Active-event-loop path.
        async def _call_from_running_loop() -> float:
            t0 = time.monotonic()
            try:
                t3_catalog._run_coro_bounded(_uninterruptible_block(), timeout_s=0.1)
                raise AssertionError("expected TimeoutError")
            except TimeoutError:
                pass
            return time.monotonic() - t0

        assert asyncio.run(_call_from_running_loop()) < 1.5
    finally:
        release.set()
