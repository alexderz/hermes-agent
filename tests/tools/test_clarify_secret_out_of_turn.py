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
