"""An ``oauth_external`` provider's cached catalog follows only its own declared identity.

Each plugin provider that owns an external sign-in says where its own session lives
(``catalog_credential_files``) and which non-secret configuration defines its catalog
(``catalog_fingerprint``). Hashing the generic ``auth.json`` / vendor credential files for such a
provider made any unrelated login refresh throw its cached model list away.
"""
import json
import os
from pathlib import Path

import pytest

from hermes_constants import get_hermes_home
from providers import register_provider, unregister_provider
from providers.base import ProviderProfile

PROVIDER = "example-external-catalog"


@pytest.fixture
def external_provider(monkeypatch, tmp_path):
    """A registered ``oauth_external`` profile with its own token dir and config fingerprint."""
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setenv("HOME", str(tmp_path))
    state = {"fingerprint": "scope-a"}
    profile = ProviderProfile(
        name=PROVIDER,
        auth_type="oauth_external",
        base_url="https://127.0.0.1:9/v1",
        catalog_credential_files=("plugin-data/example-external-catalog/sessions",),
        catalog_fingerprint=lambda: state["fingerprint"],
    )
    register_provider(profile)
    try:
        yield profile, state
    finally:
        unregister_provider(PROVIDER, expected=profile)


def _write(path, payload: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(payload, encoding="utf-8")


def test_an_unrelated_login_refresh_leaves_an_external_catalog_alone(external_provider, tmp_path) -> None:
    from hermes_cli import models

    _profile, state = external_provider
    home = get_hermes_home()
    assert home == tmp_path
    sessions = home / "plugin-data" / "example-external-catalog" / "sessions"

    baseline = models._credential_fingerprint(PROVIDER)

    # Every file the generic branch hashes: a token rotation and a pool-counter write elsewhere.
    for rel in ("auth.json", "credentials.json", ".codex/auth.json", ".claude/.credentials.json"):
        _write(tmp_path / rel, json.dumps({"credential_pool": {"other": [{"access_token": "rotated"}]}}))
    assert models._credential_fingerprint(PROVIDER) == baseline

    # The provider's own credential directory is what moves it: empty, then paired, then re-paired.
    sessions.mkdir(parents=True, exist_ok=True)
    after_empty_dir = models._credential_fingerprint(PROVIDER)
    assert after_empty_dir != baseline

    _write(sessions / "host-a.json", json.dumps({"access_token": "session-1"}))
    after_pair = models._credential_fingerprint(PROVIDER)
    assert after_pair not in {baseline, after_empty_dir}

    _write(sessions / "host-a.json", json.dumps({"access_token": "session-2"}))
    after_repair = models._credential_fingerprint(PROVIDER)
    assert after_repair not in {baseline, after_empty_dir, after_pair}

    _write(sessions / "host-b.json", json.dumps({"access_token": "session-3"}))
    after_second_host = models._credential_fingerprint(PROVIDER)
    assert after_second_host not in {baseline, after_empty_dir, after_pair, after_repair}

    # Its declared catalog scope moves it too.
    state["fingerprint"] = "scope-b"
    assert models._credential_fingerprint(PROVIDER) not in {
        baseline, after_empty_dir, after_pair, after_repair, after_second_host,
    }


def test_hidden_files_in_a_credential_directory_are_ignored(external_provider, tmp_path) -> None:
    """The token store's atomic-write temporaries must not churn the cache key."""
    from hermes_cli import models

    sessions = tmp_path / "plugin-data" / "example-external-catalog" / "sessions"
    _write(sessions / "host-a.json", json.dumps({"access_token": "session-1"}))
    before = models._credential_fingerprint(PROVIDER)
    _write(sessions / ".host-b.json.deadbeef.tmp", "{}")
    assert models._credential_fingerprint(PROVIDER) == before


def test_a_failing_catalog_fingerprint_never_breaks_the_cache_key(monkeypatch, tmp_path) -> None:
    from hermes_cli import models

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setenv("HOME", str(tmp_path))

    def _boom() -> str:
        raise RuntimeError("provider config unreadable")

    profile = ProviderProfile(
        name="example-external-broken",
        auth_type="oauth_external",
        base_url="https://127.0.0.1:9/v1",
        catalog_fingerprint=_boom,
    )
    register_provider(profile)
    try:
        fingerprint = models._credential_fingerprint(profile.name)
    finally:
        unregister_provider(profile.name, expected=profile)
    assert len(fingerprint) == 16 and int(fingerprint, 16) >= 0


def test_an_api_key_provider_still_tracks_auth_json(tmp_path) -> None:
    """The generic path is unchanged: an api_key provider's catalog is keyed by its credential files."""
    from hermes_cli import models

    home = get_hermes_home()
    before = models._credential_fingerprint("openai")
    _write(home / "auth.json", json.dumps({"credential_pool": {"openai": [{"access_token": "rotated"}]}}))
    assert models._credential_fingerprint("openai") != before


def test_an_oauth_external_profile_without_a_declared_catalog_stays_on_auth_json(monkeypatch, tmp_path) -> None:
    """No ``catalog_credential_files`` and no ``catalog_fingerprint``: its session is in auth.json.

    Opting such a profile out of the generic branch would pin its fingerprint to nothing, so a
    re-login (or a token refresh) would keep serving the previous account's catalog.
    """
    from hermes_cli import models

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setenv("HOME", str(tmp_path))
    profile = ProviderProfile(
        name="example-external-auth-json",
        auth_type="oauth_external",
        base_url="https://127.0.0.1:9/v1",
    )
    register_provider(profile)
    try:
        assert models._oauth_external_profile(profile.name) is None
        baseline = models._credential_fingerprint(profile.name)
        _write(tmp_path / "auth.json", json.dumps({"credential_pool": {"other": [{"access_token": "rotated"}]}}))
        assert models._credential_fingerprint(profile.name) != baseline
    finally:
        unregister_provider(profile.name, expected=profile)


def test_an_unreadable_credential_directory_never_raises(monkeypatch, tmp_path) -> None:
    """``iterdir`` raising ``PermissionError`` becomes ``@unreadable`` — the fingerprint still resolves."""
    from hermes_cli import models

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setenv("HOME", str(tmp_path))
    sessions = tmp_path / "plugin-data" / "example-external-unreadable" / "sessions"
    sessions.mkdir(parents=True)
    profile = ProviderProfile(
        name="example-external-unreadable",
        auth_type="oauth_external",
        base_url="https://127.0.0.1:9/v1",
        catalog_credential_files=("plugin-data/example-external-unreadable/sessions",),
    )
    register_provider(profile)
    real_iterdir = Path.iterdir

    def _deny_listing(self):
        if self == sessions:
            raise PermissionError(13, "Permission denied", str(self))
        return real_iterdir(self)

    monkeypatch.setattr(Path, "iterdir", _deny_listing)
    try:
        parts = models._oauth_external_catalog_parts(profile)
        fingerprint = models._credential_fingerprint(profile.name)
    finally:
        unregister_provider(profile.name, expected=profile)
    assert parts == [f"{sessions}@unreadable"]
    assert len(fingerprint) == 16 and int(fingerprint, 16) >= 0


def test_a_special_entry_in_a_credential_directory_is_never_opened(external_provider, tmp_path, monkeypatch) -> None:
    """Only regular files are hashed: a FIFO or subdirectory must never block the cache key.

    ``file_cache_version(..., always_digest=True)`` opens the file, and ``open()`` on a FIFO blocks
    until a writer appears, so a special entry that reached it would hang every catalog lookup.
    """
    from hermes_cli import models

    profile, _state = external_provider
    sessions = tmp_path / "plugin-data" / "example-external-catalog" / "sessions"
    sessions.mkdir(parents=True)
    _write(sessions / "host-a.json", json.dumps({"access_token": "session-1"}))
    (sessions / "nested").mkdir()
    if hasattr(os, "mkfifo"):
        # Sorts before host-a.json: a blocking open would stall this call immediately.
        os.mkfifo(sessions / "a-fifo")
    try:
        (sessions / "dangling.json").symlink_to(sessions / "gone.json")
    except OSError:
        pass  # symlink creation is not permitted on every host

    hashed: list[str] = []
    real_part = models._catalog_file_part

    def _record(label, path):
        hashed.append(label)
        return real_part(label, path)

    monkeypatch.setattr(models, "_catalog_file_part", _record)
    parts = models._oauth_external_catalog_parts(profile)

    assert hashed == ["host-a.json"]
    credential_parts = [part for part in parts if not part.startswith("catalog_fp=")]
    assert len(credential_parts) == 1 and credential_parts[0].startswith("host-a.json@")


def test_generic_provider_fingerprint_skips_special_credential_files_declared_by_other_providers(
    monkeypatch, tmp_path
) -> None:
    """The shared file hasher guards non-regular entries across all providers (e.g. xai-oauth)."""
    if not hasattr(os, "mkfifo"):
        pytest.skip("FIFO not supported on this platform")
    from hermes_cli import models

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setenv("HOME", str(tmp_path))
    fifo = tmp_path / "cred.fifo"
    os.mkfifo(fifo)
    profile = ProviderProfile(
        name="example-fifo-declarer",
        auth_type="oauth_external",
        base_url="https://127.0.0.1:9/v1",
        catalog_credential_files=(str(fifo),),
    )
    register_provider(profile)
    try:
        assert models._catalog_file_part(str(fifo), fifo) is None
        own_fp = models._credential_fingerprint(profile.name)
        other_fp = models._credential_fingerprint("xai-oauth")
    finally:
        unregister_provider(profile.name, expected=profile)
    assert len(own_fp) == 16 and len(other_fp) == 16

