"""Seam 3: one viewer-socket capture confirms the open secret question, saves through native
protected storage, and returns only the safe receipt (no value anywhere).

The confirmer is a stand-in for the plugin door; the plugin's own store integration lives in
``tests/plugins/session_questions/test_secret_resolve.py``.
"""
from __future__ import annotations

import json
import logging
import os
import stat
from types import SimpleNamespace

import pytest

from gateway import session_secret_capture as seam
from gateway.session_contract import SessionRef

SENTINEL = "seam3-" + "c0ffee5ecretvalue-4f19"  # built by concatenation: a fake value


class _Authority:
    def __init__(self, home):
        self.profile_id = str(home)
        self.sessions = {}
        self.retiring = False

    def authorize(self, actor, ref, capability):
        assert capability == "session:respond"


class _Connection:
    def __init__(self, home):
        self.authority = _Authority(home)
        self.actor = SimpleNamespace(profile_id=str(home))


def _facts(name):
    return {"secret_kind": "secret_env", "secret_facts": {"name": name}}


def _call(home, session, question, value=SENTINEL):
    ref = SessionRef(str(home), session)
    return seam.capture_out_of_turn(
        _Connection(home), ref, {"session_id": session, "question_id": question, "value": value})


@pytest.mark.asyncio
async def test_env_capture_saves_natively_and_returns_only_the_safe_receipt(tmp_path, monkeypatch, caplog):
    from hermes_cli.config import load_env
    from terminal_backends.env_passthrough import is_env_passthrough

    caplog.set_level(logging.DEBUG)
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    seen = []

    def confirmer(profile_home, session_id, question_id):
        seen.append((profile_home, session_id, question_id))
        return _facts("CAPTURE_KEY")

    release = seam.register_capture_confirmer("test-env", confirmer, profile_home=tmp_path)
    try:
        result = await _call(tmp_path, "s-env", "q-env")
    finally:
        release()

    assert result["kind"] == "secret_env" and result["name"] == "CAPTURE_KEY"
    assert result["stored_as"] == "CAPTURE_KEY"
    assert SENTINEL not in json.dumps(result)
    assert load_env()["CAPTURE_KEY"] == SENTINEL
    assert is_env_passthrough("CAPTURE_KEY")
    # The confirmer never received the value.
    assert seen == [(str(tmp_path), "s-env", "q-env")]
    assert SENTINEL not in caplog.text
    confirmed = seam.confirm_native_receipt(
        profile_home=tmp_path, session_id="s-env", question_id="q-env",
        secret_kind="secret_env", secret_facts={"name": "CAPTURE_KEY"})
    assert confirmed and confirmed["name"] == "CAPTURE_KEY" and SENTINEL not in json.dumps(confirmed)


@pytest.mark.platforms("posix")
@pytest.mark.asyncio
async def test_file_capture_returns_plan_facts_and_never_joins_the_env_allowlist(tmp_path, monkeypatch):
    import grp
    import pwd
    from terminal_backends.env_passthrough import is_env_passthrough

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    work = tmp_path / "work"
    work.mkdir()
    target = work / "deploy-key"

    def confirmer(profile_home, session_id, question_id):
        return {"secret_kind": "secret_file", "secret_facts": {
            "name": "FILE_SECRET_NAME", "path": str(target), "mode": "0600",
            "owner": pwd.getpwuid(os.geteuid()).pw_name,
            "group": grp.getgrgid(os.getegid()).gr_name}}

    release = seam.register_capture_confirmer("test-file", confirmer, profile_home=tmp_path)
    try:
        result = await _call(tmp_path, "s-file", "q-file")
    finally:
        release()

    assert result["kind"] == "secret_file" and result["path"] == str(target)
    assert (result["mode"], result["owner"], result["group"]) == (
        "0600", pwd.getpwuid(os.geteuid()).pw_name, grp.getgrgid(os.getegid()).gr_name)
    assert target.read_text(encoding="utf-8") == SENTINEL
    assert stat.S_IMODE(target.stat().st_mode) == 0o600
    assert SENTINEL not in json.dumps(result)
    assert not is_env_passthrough("FILE_SECRET_NAME")
    assert seam.confirm_native_receipt(
        profile_home=tmp_path, session_id="s-file", question_id="q-file",
        secret_kind="secret_file", secret_facts={"path": str(target)})


@pytest.mark.platforms("posix")
@pytest.mark.asyncio
async def test_an_existing_file_refuses_without_reading_or_overwriting_it(tmp_path, monkeypatch):
    from persistence.core.errors import AuthorityRefusal

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    target = tmp_path / "already-there"
    target.write_text("keep", encoding="utf-8")

    def confirmer(profile_home, session_id, question_id):
        return {"secret_kind": "secret_file", "secret_facts": {"path": str(target)}}

    release = seam.register_capture_confirmer("test-existing", confirmer, profile_home=tmp_path)
    try:
        with pytest.raises(AuthorityRefusal) as refused:
            await _call(tmp_path, "s-existing", "q-existing")
    finally:
        release()

    assert refused.value.reason == "secret_capture_refused"
    assert SENTINEL not in str(refused.value.detail)
    assert target.read_text(encoding="utf-8") == "keep"
    assert seam.confirm_native_receipt(
        profile_home=tmp_path, session_id="s-existing", question_id="q-existing",
        secret_kind="secret_file", secret_facts={"path": str(target)}) is None


@pytest.mark.asyncio
async def test_a_refused_confirmer_cancel_and_a_failed_save_stage_nothing(tmp_path, monkeypatch):
    from hermes_cli.config import load_env
    from persistence.core.errors import AuthorityRefusal

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))

    def refused(profile_home, session_id, question_id):
        return None

    release = seam.register_capture_confirmer("test-refused", refused, profile_home=tmp_path)
    try:
        with pytest.raises(AuthorityRefusal) as missing:
            await _call(tmp_path, "s-refused", "q-refused")
        assert missing.value.reason == "not_found"
        with pytest.raises(AuthorityRefusal) as cancelled:
            await _call(tmp_path, "s-refused", "q-refused", value="   ")
        assert cancelled.value.reason == "cancelled"
    finally:
        release()
    assert "CAPTURE_KEY" not in load_env()


@pytest.mark.asyncio
async def test_a_failed_save_is_a_safe_refusal_and_leaves_no_provenance(tmp_path, monkeypatch):
    from persistence.core.errors import AuthorityRefusal

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))

    def confirmer(profile_home, session_id, question_id):
        return _facts("bad name")

    release = seam.register_capture_confirmer("test-bad-name", confirmer, profile_home=tmp_path)
    try:
        with pytest.raises(AuthorityRefusal) as refused:
            await _call(tmp_path, "s-bad", "q-bad")
    finally:
        release()

    assert refused.value.reason == "secret_capture_refused"
    assert SENTINEL not in str(refused.value.detail)
    assert seam.confirm_native_receipt(
        profile_home=tmp_path, session_id="s-bad", question_id="q-bad",
        secret_kind="secret_env", secret_facts={"name": "bad name"}) is None


@pytest.mark.parametrize("value", ["pässwörd-sentinel", "пароль-секрет", "秘密鍵"])
@pytest.mark.asyncio
async def test_non_ascii_env_capture_is_refused_without_writing_or_leaking(
        tmp_path, monkeypatch, capsys, value):
    from hermes_cli.config import load_env
    from persistence.core.errors import AuthorityRefusal
    from terminal_backends.env_passthrough import is_env_passthrough

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))

    def confirmer(profile_home, session_id, question_id):
        return _facts("NON_ASCII_KEY")

    release = seam.register_capture_confirmer("test-non-ascii", confirmer, profile_home=tmp_path)
    try:
        with pytest.raises(AuthorityRefusal) as refused:
            await _call(tmp_path, "s-non-ascii", "q-non-ascii", value=value)
    finally:
        release()

    assert refused.value.reason == "secret_capture_refused" and refused.value.field == "value"
    detail = str(refused.value.detail)
    assert "NON_ASCII_KEY" in detail
    assert "ASCII characters only" in detail
    assert not any(ord(ch) > 127 for ch in detail)
    assert "U+" not in detail
    assert capsys.readouterr().err == ""
    assert "NON_ASCII_KEY" not in load_env()
    assert not is_env_passthrough("NON_ASCII_KEY")
    assert seam.confirm_native_receipt(
        profile_home=tmp_path, session_id="s-non-ascii", question_id="q-non-ascii",
        secret_kind="secret_env", secret_facts={"name": "NON_ASCII_KEY"}) is None


def test_a_shared_name_never_confirms_a_second_question(tmp_path):
    seam.record_native_capture(
        secret_kind="secret_env", receipt={"kind": "secret_env", "name": "SHARED_KEY"},
        session_id="s-shared", question_id="q-first", profile_home=tmp_path)
    assert seam.confirm_native_receipt(
        profile_home=tmp_path, session_id="s-shared", question_id="q-first",
        secret_kind="secret_env", secret_facts={"name": "SHARED_KEY"})
    assert seam.confirm_native_receipt(
        profile_home=tmp_path, session_id="s-shared", question_id="q-second",
        secret_kind="secret_env", secret_facts={"name": "SHARED_KEY"}) is None


def test_one_latent_native_save_resolves_one_question_only(tmp_path):
    seam.record_native_capture(
        secret_kind="secret_env", receipt={"kind": "secret_env", "name": "LATENT_KEY"},
        session_id="s-latent", profile_home=tmp_path)
    assert seam.confirm_native_receipt(
        profile_home=tmp_path, session_id="s-latent", question_id="q-a",
        secret_kind="secret_env", secret_facts={"name": "LATENT_KEY"})
    assert seam.confirm_native_receipt(
        profile_home=tmp_path, session_id="s-latent", question_id="q-b",
        secret_kind="secret_env", secret_facts={"name": "LATENT_KEY"}) is None


def test_a_staged_receipt_confirms_for_its_own_name_and_drops_any_value(tmp_path):
    confirmed = seam.confirm_native_receipt(
        profile_home=tmp_path, session_id="s-staged", question_id="q-staged",
        secret_kind="secret_env", secret_facts={"name": "STAGED_KEY"},
        staged_receipt={"kind": "secret_env", "name": "STAGED_KEY", "value": SENTINEL})
    assert confirmed == {"kind": "secret_env", "name": "STAGED_KEY"}
    assert seam.confirm_native_receipt(
        profile_home=tmp_path, session_id="s-staged", question_id="q-other",
        secret_kind="secret_env", secret_facts={"name": "OTHER_KEY"},
        staged_receipt={"kind": "secret_env", "name": "STAGED_KEY"}) is None


def test_capture_is_allowed_while_the_owner_drains_and_starts_no_turn():
    from gateway.drain_control import RESTART_WAIT_WS_METHODS, ws_method_refused_while_draining
    from gateway.session_controls import AuthorityConnection
    from tui_gateway.contracts.registry import CANONICAL_METHODS

    assert "secret.capture" in RESTART_WAIT_WS_METHODS
    assert ws_method_refused_while_draining(SimpleNamespace(_draining=True), "secret.capture") is False
    assert ws_method_refused_while_draining(SimpleNamespace(_draining=True), "prompt.submit") is False
    assert ws_method_refused_while_draining(SimpleNamespace(_draining=True), "session.mutate") is True
    assert "secret.capture" in CANONICAL_METHODS
    assert hasattr(AuthorityConnection, "capture_secret")


@pytest.mark.asyncio
async def test_out_of_turn_env_capture_writes_to_secondary_profile_env(tmp_path, monkeypatch):
    """Out-of-turn secret.capture for a secondary profile saves into that profile's .env only."""
    from agent.runtime_scope import bind_profile_scope
    from hermes_cli.config import load_env

    default_home = tmp_path / "default"
    secondary_home = tmp_path / "profiles" / "secondary"
    default_home.mkdir(parents=True)
    secondary_home.mkdir(parents=True)
    monkeypatch.setenv("HERMES_HOME", str(default_home))
    monkeypatch.delenv("SECONDARY_CAPTURE_KEY", raising=False)

    def confirmer(profile_home, session_id, question_id):
        return _facts("SECONDARY_CAPTURE_KEY")

    release = seam.register_capture_confirmer("test-secondary-env", confirmer, profile_home=secondary_home)
    try:
        result = await _call(secondary_home, "s-secondary", "q-secondary")
    finally:
        release()

    assert result["kind"] == "secret_env"
    assert result["stored_as"] == "SECONDARY_CAPTURE_KEY"
    assert SENTINEL not in json.dumps(result)
    assert not (default_home / ".env").exists()
    assert "SECONDARY_CAPTURE_KEY" not in os.environ
    with bind_profile_scope(secondary_home, hydrate_secrets=False):
        assert load_env()["SECONDARY_CAPTURE_KEY"] == SENTINEL
    assert seam.confirm_native_receipt(
        profile_home=secondary_home, session_id="s-secondary", question_id="q-secondary",
        secret_kind="secret_env", secret_facts={"name": "SECONDARY_CAPTURE_KEY"})
    assert seam.confirm_native_receipt(
        profile_home=default_home, session_id="s-secondary", question_id="q-secondary",
        secret_kind="secret_env", secret_facts={"name": "SECONDARY_CAPTURE_KEY"}) is None
