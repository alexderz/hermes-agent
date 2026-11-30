"""Unit tests for T3ProviderConfig and permission-hardened T3ClientTokenStore."""

from __future__ import annotations

import json
import os
import stat
import sys
import time
from pathlib import Path

import pytest

_PLUGIN_DIR = str(Path(__file__).resolve().parents[1])
if _PLUGIN_DIR not in sys.path:
    sys.path.insert(0, _PLUGIN_DIR)

from config import (
    T3ClientTokenStore,
    T3ConfigError,
    T3HostConfig,
    T3ProviderConfig,
    T3TokenExpiredError,
    T3TokenPinMismatchError,
    T3TokenRecord,
    T3TokenStoreError,
    T3TokenStorePermissionError,
    load_t3_provider_config,
)


def test_provider_config_defaults() -> None:
    cfg = load_t3_provider_config(None)
    assert cfg.primary_url == "http://127.0.0.1:3773"
    assert cfg.local_host_alias == "local"
    assert cfg.runtime_mode == "full-access"
    assert cfg.hidden_tag == "hermes-managed"
    assert cfg.instance_map == {}
    assert cfg.hosts == {}
    assert cfg.connect_timeout_s > 0
    assert cfg.turn_timeout_s is None
    assert cfg.reconnect_max_attempts == 3
    assert cfg.reconnect_window_s == 15.0
    assert cfg.known_hosts() == ("local",)


def test_provider_config_from_nested_and_direct_dict() -> None:
    raw = {
        "t3_provider": {
            "primary_url": "http://127.0.0.1:3773/",
            "local_host_alias": "primary",
            "runtime_mode": "full-access",
            "hidden_tag": "hermes-managed",
            "instance_map": {"codex": "codex-hermes", "omp": "omp-custom"},
            "hosts": {
                "peer-a": {
                    "url": "https://peer-a.example.test:8443/",
                    "environment_id": "env-peer-a",
                    "runtime_mode": "auto",
                    "instance_map": {"codex": "codex-peer"},
                },
                "peer-b": "https://peer-b.example.test",
            },
            "connect_timeout_s": 10,
            "turn_timeout_s": 300,
            "reconnect_max_attempts": 4,
            "reconnect_window_s": 20.0,
        }
    }
    cfg_nested = T3ProviderConfig.from_dict(raw)
    cfg_direct = T3ProviderConfig.from_dict(raw["t3_provider"])
    assert cfg_nested == cfg_direct
    assert cfg_nested.primary_url == "http://127.0.0.1:3773"
    assert cfg_nested.known_hosts() == ("primary", "peer-a", "peer-b")
    assert cfg_nested.url_for_host("primary") == "http://127.0.0.1:3773"
    assert cfg_nested.url_for_host("peer-a") == "https://peer-a.example.test:8443"
    assert cfg_nested.url_for_host("peer-b") == "https://peer-b.example.test"
    assert cfg_nested.url_for_host("unknown") is None
    assert cfg_nested.instance_map_for_host("peer-a") == {"codex": "codex-peer", "omp": "omp-custom"}
    assert cfg_nested.runtime_mode_for_host("peer-a") == "auto"
    assert cfg_nested.runtime_mode_for_host("primary") == "full-access"


@pytest.mark.parametrize(
    "bad_cfg",
    [
        {"primary_url": ""},
        {"local_host_alias": "../escape"},
        {"runtime_mode": ""},
        {"hidden_tag": "bad tag/with spaces"},
        {"connect_timeout_s": 0},
        {"turn_timeout_s": -5},
        {"reconnect_max_attempts": 0},
        {"reconnect_max_attempts": True},
        {"reconnect_window_s": -1.0},
        {"hosts": {"BAD_HOST": "https://peer.example.test"}},
        {"hosts": {"sibling": {"url": "http://127.0.0.1:3775", "local": None}}},
        {"hosts": {"sibling": {"url": "http://127.0.0.1:3775", "local": "true"}}},
        {"hosts": {"sibling": {"url": "http://127.0.0.1:3775", "local": 1}}},
        {"hosts": {"sibling": {"url": "http://127.0.0.1:3775", "local": []}}},
        {"instance_map": {"codex": ""}},
    ],
)
def test_provider_config_validation_errors(bad_cfg: dict) -> None:
    with pytest.raises(T3ConfigError):
        T3ProviderConfig.from_dict(bad_cfg)


def test_host_local_optin_parsing_and_helper() -> None:
    cfg = T3ProviderConfig.from_dict(
        {
            "primary_url": "http://127.0.0.1:3773",
            "local_host_alias": "primary",
            "hosts": {
                "local-sibling": {"url": "http://127.0.0.1:3775", "local": True},
                "tunneled-peer": {"url": "http://127.0.0.1:4773", "local": False},
                "default-peer": {"url": "http://127.0.0.1:5773"},
                "url-only-peer": "http://127.0.0.1:6773",
                "null-peer": None,
            },
        }
    )
    assert cfg.hosts["local-sibling"].local is True
    assert cfg.hosts["tunneled-peer"].local is False
    assert cfg.hosts["default-peer"].local is False
    assert cfg.hosts["url-only-peer"].local is False
    assert cfg.hosts["null-peer"].local is False

    assert cfg.is_host_local("primary") is True
    assert cfg.is_host_local("local-sibling") is True
    assert cfg.is_host_local("tunneled-peer") is False
    assert cfg.is_host_local("default-peer") is False
    assert cfg.is_host_local("url-only-peer") is False
    assert cfg.is_host_local("unknown") is False
    assert cfg.is_host_local("") is False

    with pytest.raises(T3ConfigError, match="must be a boolean"):
        T3HostConfig(alias="sibling", local="true")  # type: ignore[arg-type]


def test_turn_timeout_is_opt_in() -> None:
    """Unset means no wall-clock turn bound: a long delegated build is work, not a hang."""
    assert T3ProviderConfig().turn_timeout_s is None
    assert load_t3_provider_config(None).turn_timeout_s is None
    assert T3ProviderConfig.from_dict({}).turn_timeout_s is None
    assert T3ProviderConfig.from_dict({"turn_timeout_s": None}).turn_timeout_s is None
    assert T3ProviderConfig.from_dict({"turn_timeout_s": 0}).turn_timeout_s is None
    assert T3ProviderConfig.from_dict({"turn_timeout_s": 0.0}).turn_timeout_s is None
    assert T3ProviderConfig.from_dict({"turn_timeout_s": 300}).turn_timeout_s == 300.0
    assert T3ProviderConfig.from_dict({"turn_timeout_s": 12.5}).turn_timeout_s == 12.5
    assert T3ProviderConfig.from_dict({"t3_provider": {"turn_timeout_s": 90}}).turn_timeout_s == 90.0


@pytest.mark.parametrize(
    "bad_value",
    [-5, -0.5, True, False, "300", float("nan"), float("inf"), float("-inf")],
)
def test_turn_timeout_rejects_invalid_values(bad_value: object) -> None:
    with pytest.raises(T3ConfigError):
        T3ProviderConfig.from_dict({"turn_timeout_s": bad_value})


def test_token_store_path_and_permissions_on_write_and_read(tmp_path: Path) -> None:
    store = T3ClientTokenStore(hermes_home=tmp_path)
    expected_path = tmp_path / "plugin-data" / "t3-provider" / "tokens" / "primary.json"
    assert store.token_path("primary") == expected_path

    record = T3TokenRecord(
        access_token="tok-secret-canary-12345",
        expires_at=time.time() + 3600,
        environment_id="env-local-1",
        base_url="http://127.0.0.1:3773",
    )
    assert "tok-secret-canary-12345" not in repr(record)

    old_umask = os.umask(0o000)
    try:
        saved = store.save("primary", record)
    finally:
        os.umask(old_umask)

    assert saved == expected_path
    assert stat.S_IMODE(os.lstat(store.tokens_dir).st_mode) == 0o700
    assert stat.S_IMODE(os.lstat(saved).st_mode) == 0o600

    loaded = store.load(
        "primary",
        expected_environment_id="env-local-1",
        expected_base_url="http://127.0.0.1:3773/",
    )
    assert loaded == record


@pytest.mark.parametrize("bad_mode", [0o644, 0o640, 0o604, 0o660, 0o700])
def test_token_store_refuses_wider_file_permissions_on_read(tmp_path: Path, bad_mode: int) -> None:
    store = T3ClientTokenStore(hermes_home=tmp_path)
    rec = T3TokenRecord(
        access_token="tok-perm-check",
        expires_at=time.time() + 3600,
        environment_id="env-1",
        base_url="http://127.0.0.1:3773",
    )
    path = store.save("primary", rec)
    os.chmod(path, bad_mode)
    with pytest.raises(T3TokenStorePermissionError):
        store.load("primary")


@pytest.mark.parametrize("bad_dir_mode", [0o755, 0o750, 0o705, 0o777])
def test_token_store_refuses_wider_dir_permissions_on_read(tmp_path: Path, bad_dir_mode: int) -> None:
    store = T3ClientTokenStore(hermes_home=tmp_path)
    rec = T3TokenRecord(
        access_token="tok-dir-check",
        expires_at=time.time() + 3600,
        environment_id="env-1",
        base_url="http://127.0.0.1:3773",
    )
    store.save("primary", rec)
    os.chmod(store.tokens_dir, bad_dir_mode)
    try:
        with pytest.raises(T3TokenStorePermissionError):
            store.load("primary")
    finally:
        os.chmod(store.tokens_dir, 0o700)


def test_token_store_save_refuses_existing_wider_dir_without_chmodding(tmp_path: Path) -> None:
    store = T3ClientTokenStore(hermes_home=tmp_path)
    store.tokens_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(store.tokens_dir, 0o755)
    rec = T3TokenRecord(
        access_token="tok-no-chmod",
        expires_at=time.time() + 3600,
        environment_id="env-1",
        base_url="http://127.0.0.1:3773",
    )
    try:
        with pytest.raises(T3TokenStorePermissionError):
            store.save("primary", rec)
        # Directory permissions must remain untouched (0o755) and no token file written.
        assert stat.S_IMODE(os.lstat(store.tokens_dir).st_mode) == 0o755
        assert not store.token_path("primary").exists()
    finally:
        os.chmod(store.tokens_dir, 0o700)


def test_token_store_refuses_symlinks(tmp_path: Path) -> None:
    store = T3ClientTokenStore(hermes_home=tmp_path)
    store.tokens_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(store.tokens_dir, 0o700)
    real_file = tmp_path / "real.json"
    real_file.write_text("{}", encoding="utf-8")
    os.chmod(real_file, 0o600)
    link_path = store.token_path("primary")
    link_path.symlink_to(real_file)

    with pytest.raises(T3TokenStorePermissionError):
        store.load("primary")

    rec = T3TokenRecord(
        access_token="tok-symlink-test",
        expires_at=time.time() + 3600,
        environment_id="env-1",
        base_url="http://127.0.0.1:3773",
    )
    with pytest.raises(T3TokenStorePermissionError):
        store.save("primary", rec)


def test_token_store_url_pinning_and_environment_validation(tmp_path: Path) -> None:
    store = T3ClientTokenStore(hermes_home=tmp_path)
    rec = T3TokenRecord(
        access_token="tok-peer-1",
        expires_at=time.time() + 3600,
        environment_id="env-peer-1",
        base_url="https://peer-1.example.test:443",
    )
    store.save("peer-1", rec)

    # Canonical URL matches default port 443 and trailing slash.
    loaded = store.load(
        "peer-1",
        expected_environment_id="env-peer-1",
        expected_base_url="https://PEER-1.example.test/",
    )
    assert loaded == rec

    # Changed base_url for same environment_id must be refused.
    with pytest.raises(T3TokenPinMismatchError):
        store.load(
            "peer-1",
            expected_environment_id="env-peer-1",
            expected_base_url="https://other-peer.example.test",
        )

    # Changed port must be refused.
    with pytest.raises(T3TokenPinMismatchError):
        store.load(
            "peer-1",
            expected_environment_id="env-peer-1",
            expected_base_url="https://peer-1.example.test:8443",
        )

    # Changed environment_id must be refused.
    with pytest.raises(T3TokenPinMismatchError):
        store.load(
            "peer-1",
            expected_environment_id="env-peer-2",
            expected_base_url="https://peer-1.example.test",
        )


def test_token_store_expiry_and_iso8601_timestamp(tmp_path: Path) -> None:
    store = T3ClientTokenStore(hermes_home=tmp_path)
    rec = T3TokenRecord(
        access_token="tok-exp",
        expires_at=1000.0,
        environment_id="env-exp",
        base_url="http://127.0.0.1:3773",
    )
    store.save("primary", rec)

    with pytest.raises(T3TokenExpiredError, match="hermes t3 pair"):
        store.load("primary", now=1001.0)

    assert store.load("primary", check_expiry=False, now=1001.0) == rec
    assert store.load("primary", now=900.0, leeway_s=30.0) == rec
    with pytest.raises(T3TokenExpiredError):
        store.load("primary", now=980.0, leeway_s=30.0)

    # ISO-8601 string expires_at on disk is parsed cleanly.
    path = store.token_path("primary")
    data = json.loads(path.read_text(encoding="utf-8"))
    data["expires_at"] = "2099-01-01T00:00:00Z"
    path.write_text(json.dumps(data), encoding="utf-8")
    os.chmod(path, 0o600)
    iso_loaded = store.load("primary", now=1700000000.0)
    assert iso_loaded is not None and iso_loaded.expires_at > 4000000000.0


def test_token_store_host_traversal_rejected_and_delete(tmp_path: Path) -> None:
    store = T3ClientTokenStore(hermes_home=tmp_path)
    for bad in ("../etc", "a/b", "", "UPPER", "host_1"):
        with pytest.raises(T3TokenStoreError):
            store.token_path(bad)

    assert store.load("missing") is None
    assert store.delete("missing") is False
    rec = T3TokenRecord(
        access_token="tok-del",
        expires_at=time.time() + 3600,
        environment_id="env-del",
        base_url="http://127.0.0.1:3773",
    )
    store.save("peer-1", rec)
    assert store.delete("peer-1") is True
    assert store.load("peer-1") is None
