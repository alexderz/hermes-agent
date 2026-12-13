"""The shared save-and-receipt step: the in-turn clarify path and seam 3 use the same safe facts,
the same allowlist rule, and the same native capture provenance.
"""
from __future__ import annotations

import grp
import json
import os
import pwd
import stat

import pytest

from agent.secret_file_writer import destination_of, secret_file_answer
from gateway import session_secret_capture as seam
from gateway.session_context import scoped_current_session_id
from hermes_cli.config import load_env, save_env_value_secure
from tools import clarify_secret
from tools.clarify_tool import clarify_tool
from tools.skills_tool import bind_turn_secret_capture

pytestmark = pytest.mark.platforms("posix")

SENTINEL = "shared-step-" + "f0e1d2c3b4a5-6f70"  # built by concatenation: a fake value
QUESTION = [{"question": "Deploy key, used by the release script"}]


def _never_called(_questions):
    raise AssertionError("a secret question must not reach the plain clarify card")


class _Card:
    accepts_secret_file = True

    def __init__(self, value=SENTINEL):
        self.value = value

    def __call__(self, name, prompt, metadata=None):
        return {**save_env_value_secure(name, self.value), "skipped": False}


class _FileCard:
    accepts_secret_file = True

    def __init__(self, value=SENTINEL):
        self.value = value

    def __call__(self, name, prompt, metadata=None):
        return secret_file_answer(destination_of(metadata), self.value)


def test_capture_env_secret_returns_the_safe_receipt_and_joins_the_allowlist(tmp_path, monkeypatch):
    from terminal_backends.env_passthrough import is_env_passthrough

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    receipt = clarify_secret.capture_env_secret(
        "SHARED_ENV_KEY", SENTINEL, session_id="s-tools", question_id="q-tools", profile_home=tmp_path)

    assert receipt == {"kind": "secret_env", "name": "SHARED_ENV_KEY", "stored_as": "SHARED_ENV_KEY"}
    assert SENTINEL not in json.dumps(receipt)
    assert load_env()["SHARED_ENV_KEY"] == SENTINEL
    assert is_env_passthrough("SHARED_ENV_KEY")
    assert seam.confirm_native_receipt(
        profile_home=tmp_path, session_id="s-tools", question_id="q-tools",
        secret_kind="secret_env", secret_facts={"name": "SHARED_ENV_KEY"})


@pytest.mark.parametrize("value", ["pässwörd-sentinel", "пароль-секрет", "秘密鍵"])
def test_capture_env_secret_refuses_non_ascii_without_writing_or_leaking(
        tmp_path, monkeypatch, capsys, value):
    from terminal_backends.env_passthrough import is_env_passthrough

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    capsys.readouterr()
    with pytest.raises(clarify_secret.SecretCaptureRefusal) as refused:
        clarify_secret.capture_env_secret(
            "NON_ASCII_KEY", value, session_id="s-non-ascii", question_id="q-non-ascii",
            profile_home=tmp_path)

    message = str(refused.value)
    assert "NON_ASCII_KEY" in message
    assert "ASCII characters only" in message
    assert value not in message
    assert not any(ord(ch) > 127 and ch in message for ch in value)
    assert "U+" not in message
    assert capsys.readouterr().err == ""
    assert "NON_ASCII_KEY" not in load_env()
    assert not is_env_passthrough("NON_ASCII_KEY")
    assert seam.confirm_native_receipt(
        profile_home=tmp_path, session_id="s-non-ascii", question_id="q-non-ascii",
        secret_kind="secret_env", secret_facts={"name": "NON_ASCII_KEY"}) is None


@pytest.mark.parametrize("value", ["\r\n", "\n", "\r", "\r\n\r\n"])
def test_capture_env_secret_refuses_a_crlf_only_value(tmp_path, monkeypatch, capsys, value):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    capsys.readouterr()
    with pytest.raises(clarify_secret.SecretCaptureRefusal) as refused:
        clarify_secret.capture_env_secret(
            "EMPTY_KEY", value, session_id="s-empty", question_id="q-empty", profile_home=tmp_path)

    assert "secret value cannot be empty" in str(refused.value)
    assert capsys.readouterr().err == ""
    assert "EMPTY_KEY" not in load_env()


def test_capture_env_secret_strips_crlf_before_saving(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    receipt = clarify_secret.capture_env_secret(
        "CRLF_KEY", SENTINEL + "\r\n", session_id="s-crlf", question_id="q-crlf",
        profile_home=tmp_path)

    assert receipt["stored_as"] == "CRLF_KEY"
    assert load_env()["CRLF_KEY"] == SENTINEL
    assert SENTINEL not in json.dumps(receipt)
    assert capsys.readouterr().err == ""


def test_capture_file_secret_returns_only_plan_facts(tmp_path):
    target = tmp_path / "shared-key"
    destination = {"kind": "file", "path": str(target), "mode": "0600",
                   "owner": pwd.getpwuid(os.geteuid()).pw_name,
                   "group": grp.getgrgid(os.getegid()).gr_name}
    receipt = clarify_secret.capture_file_secret(
        destination, SENTINEL, session_id="s-file", question_id="q-file", profile_home=tmp_path)

    assert receipt["path"] == str(target) and receipt["saved_to"] == str(target)
    assert set(receipt) <= {"kind", "path", "mode", "owner", "group", "saved_to", "bytes", "warning"}
    assert SENTINEL not in json.dumps(receipt)
    assert target.read_text(encoding="utf-8") == SENTINEL
    assert stat.S_IMODE(target.stat().st_mode) == 0o600


def test_a_failed_file_save_raises_a_value_free_refusal():
    with pytest.raises(clarify_secret.SecretCaptureRefusal) as refused:
        clarify_secret.file_secret_receipt(
            {"path": "/nope"}, {"success": False, "error": "nothing was written"})
    assert "nothing was written" in str(refused.value)
    assert SENTINEL not in str(refused.value)


def test_in_turn_env_save_records_provenance_for_the_bound_session(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    with bind_turn_secret_capture(_Card()), scoped_current_session_id("session-in-turn"):
        raw = clarify_tool(QUESTION, callback=_never_called, secret_env="IN_TURN_KEY")

    assert SENTINEL not in raw
    assert seam.confirm_native_receipt(
        profile_home=tmp_path, session_id="session-in-turn", question_id="q-in-turn",
        secret_kind="secret_env", secret_facts={"name": "IN_TURN_KEY"})
    assert seam.confirm_native_receipt(
        profile_home=tmp_path, session_id="session-in-turn", question_id="q-another",
        secret_kind="secret_env", secret_facts={"name": "IN_TURN_KEY"}) is None
    assert seam.confirm_native_receipt(
        profile_home=tmp_path, session_id="another-session", question_id="q-in-turn",
        secret_kind="secret_env", secret_facts={"name": "IN_TURN_KEY"}) is None


def test_in_turn_file_save_records_the_plan_facts_for_the_bound_session(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    work = tmp_path / "work"
    work.mkdir()
    target = work / "in-turn-key"
    with bind_turn_secret_capture(_FileCard()), scoped_current_session_id("session-file"):
        raw = clarify_tool(QUESTION, callback=_never_called,
                           secret_file={"name": "release key", "path": str(target)})

    assert SENTINEL not in raw
    receipt = seam.confirm_native_receipt(
        profile_home=tmp_path, session_id="session-file", question_id="q-in-turn-file",
        secret_kind="secret_file", secret_facts={"path": str(target)})
    assert receipt and receipt["path"] == str(target) and SENTINEL not in json.dumps(receipt)
    assert seam.confirm_native_receipt(
        profile_home=tmp_path, session_id="session-file", question_id="q-other-file",
        secret_kind="secret_file", secret_facts={"path": str(target)}) is None


def test_capture_env_secret_routes_to_target_secondary_profile(tmp_path, monkeypatch):
    """Out-of-turn capture with an explicit profile_home writes that profile's .env, not launch home."""
    from agent.runtime_scope import bind_profile_scope
    from terminal_backends.env_passthrough import (
        clear_env_passthrough,
        is_env_passthrough,
        record_delegated_env_capture,
    )

    default_home = tmp_path / "default"
    secondary_home = tmp_path / "profiles" / "secondary"
    default_home.mkdir(parents=True)
    secondary_home.mkdir(parents=True)
    monkeypatch.setenv("HERMES_HOME", str(default_home))
    monkeypatch.delenv("SECONDARY_ENV_KEY", raising=False)
    clear_env_passthrough()

    # Delegated isolation in launch home must not block secondary profile's passthrough check.
    record_delegated_env_capture("SECONDARY_ENV_KEY")

    receipt = clarify_secret.capture_env_secret(
        "SECONDARY_ENV_KEY",
        SENTINEL,
        session_id="s-secondary",
        question_id="q-secondary",
        profile_home=secondary_home,
    )

    assert receipt == {
        "kind": "secret_env",
        "name": "SECONDARY_ENV_KEY",
        "stored_as": "SECONDARY_ENV_KEY",
    }
    assert SENTINEL not in json.dumps(receipt)
    assert not (default_home / ".env").exists()
    assert "SECONDARY_ENV_KEY" not in os.environ
    with bind_profile_scope(secondary_home, hydrate_secrets=False):
        assert load_env()["SECONDARY_ENV_KEY"] == SENTINEL
        assert is_env_passthrough("SECONDARY_ENV_KEY")
    assert seam.confirm_native_receipt(
        profile_home=secondary_home, session_id="s-secondary", question_id="q-secondary",
        secret_kind="secret_env", secret_facts={"name": "SECONDARY_ENV_KEY"})
    assert seam.confirm_native_receipt(
        profile_home=default_home, session_id="s-secondary", question_id="q-secondary",
        secret_kind="secret_env", secret_facts={"name": "SECONDARY_ENV_KEY"}) is None


def test_env_secret_receipt_delegated_records_isolation_under_profile_home(tmp_path, monkeypatch):
    """Delegated receipt isolation marker lands under profile_home, never the ambient launch home."""
    from terminal_backends.env_passthrough import (
        drop_delegated_env_capture_cache,
        is_delegated_env_isolated,
    )

    default_home = tmp_path / "default"
    secondary_home = tmp_path / "profiles" / "secondary"
    default_home.mkdir(parents=True)
    secondary_home.mkdir(parents=True)
    monkeypatch.setenv("HERMES_HOME", str(default_home))
    drop_delegated_env_capture_cache()

    clarify_secret.env_secret_receipt(
        "ISO_SECONDARY_KEY",
        {"success": True, "skipped": False},
        session_id="s-iso",
        profile_home=secondary_home,
        delegated=True,
    )

    assert not (default_home / "delegated_captured_env.json").exists()
    assert (secondary_home / "delegated_captured_env.json").exists()
    assert is_delegated_env_isolated("ISO_SECONDARY_KEY", profile_home=secondary_home)
    assert not is_delegated_env_isolated("ISO_SECONDARY_KEY", profile_home=default_home)


def test_profile_secret_scope_pinned_launch_home_mirrored_env_does_not_leak(tmp_path, monkeypatch):
    """When launch home is pinned and HERMES_HOME mirrors a secondary home, bind_profile_scope still runs."""
    from agent.runtime_scope import bind_profile_scope
    from hermes_constants import pin_process_hermes_home

    default_home = tmp_path / "default"
    secondary_home = tmp_path / "profiles" / "secondary"
    default_home.mkdir(parents=True)
    secondary_home.mkdir(parents=True)
    monkeypatch.setenv("HERMES_HOME", str(secondary_home))
    monkeypatch.delenv("MIRRORED_SEC_KEY", raising=False)
    pin_process_hermes_home(default_home)
    try:
        clarify_secret.capture_env_secret(
            "MIRRORED_SEC_KEY",
            SENTINEL,
            session_id="s-mirror",
            question_id="q-mirror",
            profile_home=secondary_home,
        )
    finally:
        pin_process_hermes_home(None)

    assert not (default_home / ".env").exists()
    assert "MIRRORED_SEC_KEY" not in os.environ
    with bind_profile_scope(secondary_home, hydrate_secrets=False):
        assert load_env()["MIRRORED_SEC_KEY"] == SENTINEL


def test_profile_secret_scope_rebinds_when_secret_scope_belongs_to_another_profile(tmp_path, monkeypatch):
    """A mismatched current_secret_scope (profile A) must not receive profile B's captured secret."""
    from agent.runtime_scope import bind_profile_scope
    from hermes_scope import BoundSecrets, push_state

    default_home = tmp_path / "default"
    profile_a = tmp_path / "profiles" / "alpha"
    profile_b = tmp_path / "profiles" / "beta"
    default_home.mkdir(parents=True)
    profile_a.mkdir(parents=True)
    profile_b.mkdir(parents=True)
    monkeypatch.setenv("HERMES_HOME", str(default_home))
    monkeypatch.delenv("SPLIT_BETA_KEY", raising=False)

    scope_a = {"ALPHA_ONLY": "keep"}
    with push_state(home=str(profile_b), secrets=BoundSecrets(scope_a, str(profile_a))):
        clarify_secret.capture_env_secret(
            "SPLIT_BETA_KEY",
            SENTINEL,
            session_id="s-split",
            question_id="q-split",
            profile_home=profile_b,
        )

    assert "SPLIT_BETA_KEY" not in scope_a
    assert "SPLIT_BETA_KEY" not in os.environ
    assert not (profile_a / ".env").exists()
    with bind_profile_scope(profile_b, hydrate_secrets=False):
        assert load_env()["SPLIT_BETA_KEY"] == SENTINEL


def test_profile_secret_scope_binds_under_multiplex_without_secret_scope(tmp_path, monkeypatch):
    """Under multiplex_active with no secret scope, profile_secret_scope binds instead of raising UnscopedSecretError."""
    from agent.secret_scope import (
        current_secret_scope,
        get_secret,
        reset_multiplex_context,
        set_multiplex_context,
    )

    default_home = tmp_path / "default"
    default_home.mkdir(parents=True)
    monkeypatch.setenv("HERMES_HOME", str(default_home))
    monkeypatch.delenv("MUX_UNSCOPED_KEY", raising=False)

    token = set_multiplex_context(True)
    try:
        assert current_secret_scope() is None
        with clarify_secret.profile_secret_scope(default_home):
            assert current_secret_scope() is not None
            assert get_secret("MUX_UNSCOPED_KEY") is None
        clarify_secret.capture_env_secret(
            "MUX_UNSCOPED_KEY",
            SENTINEL,
            session_id="s-mux",
            question_id="q-mux",
            profile_home=default_home,
        )
    finally:
        reset_multiplex_context(token)

    assert load_env()["MUX_UNSCOPED_KEY"] == SENTINEL


def test_profile_secret_scope_preserves_live_same_turn_secret_scope(tmp_path, monkeypatch):
    """When the turn's live secret scope already owns profile_home, in-place updates remain visible."""
    from agent.runtime_scope import bind_profile_scope
    from agent.secret_scope import current_secret_scope

    default_home = tmp_path / "default"
    secondary_home = tmp_path / "profiles" / "secondary"
    default_home.mkdir(parents=True)
    secondary_home.mkdir(parents=True)
    monkeypatch.setenv("HERMES_HOME", str(default_home))
    monkeypatch.delenv("SAME_TURN_SEC_KEY", raising=False)

    with bind_profile_scope(secondary_home, hydrate_secrets=False):
        live_scope = current_secret_scope()
        assert isinstance(live_scope, dict)
        clarify_secret.capture_env_secret(
            "SAME_TURN_SEC_KEY",
            SENTINEL,
            session_id="s-turn",
            question_id="q-turn",
            profile_home=secondary_home,
        )
        assert live_scope.get("SAME_TURN_SEC_KEY") == SENTINEL
        assert "SAME_TURN_SEC_KEY" not in os.environ
        assert load_env()["SAME_TURN_SEC_KEY"] == SENTINEL
