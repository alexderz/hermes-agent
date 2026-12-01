"""Unit tests for `hermes t3` CLI subcommands (pair, status, tools-token)."""

from __future__ import annotations

import argparse
import io
import json
import logging
import stat
import sys
import time
from pathlib import Path
from typing import Any

import pytest

_PLUGIN_DIR = Path(__file__).resolve().parents[1]
if str(_PLUGIN_DIR) not in sys.path:
    sys.path.insert(0, str(_PLUGIN_DIR))

import importlib.util


def _load_plugin_cli() -> Any:
    spec = importlib.util.spec_from_file_location("t3_provider_cli_under_test", _PLUGIN_DIR / "cli.py")
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules["t3_provider_cli_under_test"] = mod
    spec.loader.exec_module(mod)
    return mod


t3_cli: Any = _load_plugin_cli()
from config import T3ClientTokenStore, T3TokenRecord


def _build_parser() -> argparse.ArgumentParser:
    root = argparse.ArgumentParser(prog="hermes")
    sub = root.add_subparsers(dest="command")
    t3_p = sub.add_parser("t3")
    t3_cli.setup_t3_parser(t3_p)
    return root


def _run_cli(argv: list[str]) -> int:
    parser = _build_parser()
    args = parser.parse_args(["t3", *argv])
    return t3_cli.handle_t3_command(args)


class _FakeStdin(io.StringIO):
    def __init__(self, text: str, *, tty: bool) -> None:
        super().__init__(text)
        self._tty = tty

    def isatty(self) -> bool:
        return self._tty


class _StubRpcClient:
    def __init__(
        self,
        base_url: str,
        *,
        access_token: str,
        settings: dict[str, Any],
        peers: list[dict[str, Any]] | None = None,
        **kw: Any,
    ) -> None:
        self.base_url = base_url
        self.access_token = access_token
        self._settings = settings
        self._peers = list(peers or [])
        self.connected = False
        self.closed = False

    async def connect(self) -> None:
        self.connected = True

    async def close(self) -> None:
        self.closed = True

    async def server_get_settings(self) -> dict[str, Any]:
        return dict(self._settings)

    async def peer_links_list(self) -> list[dict[str, Any]]:
        return list(self._peers)


def test_pair_rejects_code_via_cli_argv() -> None:
    parser = _build_parser()
    with pytest.raises(SystemExit):
        parser.parse_args(["t3", "pair", "--code", "secret-code"])
    with pytest.raises(SystemExit):
        parser.parse_args(["t3", "pair", "secret-code"])


def test_pair_reads_stdin_saves_0600_token_and_verifies_ws(tmp_path: Path, monkeypatch, capsys) -> None:
    hermes_home = tmp_path / "hermes_home"
    monkeypatch.setenv("HERMES_HOME", str(hermes_home))
    monkeypatch.setattr(t3_cli, "load_config", lambda: {"t3_provider": {"local_host_alias": "primary"}})
    monkeypatch.setattr(sys, "stdin", _FakeStdin("one-time-code-xyz\n", tty=False))

    exchanged: list[tuple[str, str, str]] = []

    async def fake_exchange(url: str, code: str, client_label: str = "hermes", **kw: Any) -> dict[str, Any]:
        exchanged.append((url, code, client_label))
        return {
            "access_token": "super-secret-client-token",
            "expires_at": time.time() + 86400,
            "environment_id": "env-primary",
        }

    created_clients: list[_StubRpcClient] = []

    def fake_client(url: str, *, access_token: str, **kw: Any) -> _StubRpcClient:
        c = _StubRpcClient(
            url,
            access_token=access_token,
            settings={"hiddenThreadTags": ["other-tag"]},
        )
        created_clients.append(c)
        return c

    monkeypatch.setattr(t3_cli, "exchange_pairing_code", fake_exchange)
    monkeypatch.setattr(t3_cli, "T3RpcClient", fake_client)

    rc = _run_cli(["pair", "--url", "http://127.0.0.1:3773", "--label", "hermes-cli"])
    assert rc == 0
    assert exchanged == [("http://127.0.0.1:3773", "one-time-code-xyz", "hermes-cli")]
    assert len(created_clients) == 1
    assert created_clients[0].connected is True
    assert created_clients[0].closed is True

    captured = capsys.readouterr()
    # Secrets must NEVER appear on stdout or stderr.
    assert "one-time-code-xyz" not in captured.out + captured.err
    assert "super-secret-client-token" not in captured.out + captured.err
    # Missing hermes-managed tag must produce a warning on stderr.
    assert "hiddenThreadTags" in captured.err
    assert "hermes-managed" in captured.err

    tok_file = hermes_home / "plugin-data" / "t3-provider" / "tokens" / "primary.json"
    assert tok_file.is_file()
    assert stat.S_IMODE(tok_file.stat().st_mode) == 0o600
    assert stat.S_IMODE(tok_file.parent.stat().st_mode) == 0o700


def test_pair_tty_uses_getpass_and_rejects_insecure_http_url(tmp_path: Path, monkeypatch, capsys) -> None:
    hermes_home = tmp_path / "hermes_home"
    monkeypatch.setenv("HERMES_HOME", str(hermes_home))
    monkeypatch.setattr(t3_cli, "load_config", dict)
    monkeypatch.setattr(sys, "stdin", _FakeStdin("", tty=True))

    # Insecure non-loopback non-tailnet http:// URL must fail before getpass.
    prompted = False

    def fail_if_prompted(_prompt: str = "") -> str:
        nonlocal prompted
        prompted = True
        return "masked-code-123"

    monkeypatch.setattr(t3_cli.getpass, "getpass", fail_if_prompted)
    rc_bad = _run_cli(["pair", "--url", "http://192.0.2.50:3773"])
    assert rc_bad == 1
    assert prompted is False

    # Valid HTTPS URL uses getpass.
    async def fake_exchange(url: str, code: str, client_label: str = "hermes", **kw: Any) -> dict[str, Any]:
        assert code == "masked-code-123"
        return {"access_token": "tok-https", "expires_at": time.time() + 3600, "environment_id": "env-sec"}

    monkeypatch.setattr(t3_cli, "exchange_pairing_code", fake_exchange)
    monkeypatch.setattr(
        t3_cli,
        "T3RpcClient",
        lambda url, *, access_token, **kw: _StubRpcClient(
            url, access_token=access_token, settings={"hiddenThreadTags": ["hermes-managed"]}
        ),
    )
    rc_ok = _run_cli(["pair", "--url", "https://t3-peer.example.internal", "--host", "peer-a"])
    assert rc_ok == 0
    assert prompted is True
    captured = capsys.readouterr()
    assert "masked-code-123" not in captured.out + captured.err
    assert "tok-https" not in captured.out + captured.err
    assert "Warning:" not in captured.err


def test_status_reports_primary_instances_tags_and_peers(tmp_path: Path, monkeypatch, capsys) -> None:
    hermes_home = tmp_path / "hermes_home"
    monkeypatch.setenv("HERMES_HOME", str(hermes_home))
    monkeypatch.setattr(
        t3_cli,
        "load_config",
        lambda: {
            "t3_provider": {
                "primary_url": "http://127.0.0.1:3773",
                "local_host_alias": "primary",
                "instance_map": {"omp": "omp-hermes"},
            }
        },
    )
    store = T3ClientTokenStore(hermes_home=hermes_home)
    store.save(
        "primary",
        T3TokenRecord(
            access_token="tok-primary",
            expires_at=time.time() + 3600,
            environment_id="env-primary",
            base_url="http://127.0.0.1:3773",
        ),
    )

    monkeypatch.setattr(
        t3_cli,
        "T3RpcClient",
        lambda url, *, access_token, **kw: _StubRpcClient(
            url,
            access_token=access_token,
            settings={
                "hiddenThreadTags": ["hermes-managed"],
                "providers": {"omp-hermes": {}, "codex-hermes": {}, "codex": {}},
            },
            peers=[
                {
                    "environmentId": "env-peer-a",
                    "label": "peer-a",
                    "status": "connected",
                    "urls": ["https://t3-peer.example.internal"],
                }
            ],
        ),
    )

    rc = _run_cli(["status", "--json"])
    assert rc == 0
    data = json.loads(capsys.readouterr().out)
    assert data["primary"]["reachable"] is True
    assert data["primary"]["managed_tag_hidden"] is True
    assert data["discovered_hermes_instances"] == ["codex-hermes", "omp-hermes"]
    assert len(data["peers"]) == 1
    assert data["peers"][0]["alias"] == "peer-a"
    assert data["peers"][0]["status"] == "connected"
    assert "tok-primary" not in json.dumps(data)


def test_tools_token_create_rotate_list_and_revoke(tmp_path: Path, monkeypatch, capsys) -> None:
    hermes_home = tmp_path / "hermes_home"
    monkeypatch.setenv("HERMES_HOME", str(hermes_home))
    monkeypatch.setattr(t3_cli, "load_config", dict)

    # Create token for primary: plaintext goes ONLY to stdout, hint goes to stderr.
    rc = _run_cli(["tools-token", "create", "primary", "--tools", "skills_list,skill_view"])
    assert rc == 0
    cap = capsys.readouterr()
    plaintext = cap.out.strip()
    assert len(plaintext) >= 32
    assert plaintext not in cap.err
    assert "primary" in cap.err

    # Duplicate active create without --force fails.
    rc_dup = _run_cli(["tools-token", "create", "primary"])
    assert rc_dup == 1
    assert capsys.readouterr().out == ""

    # --force rotates atomically and emits a new plaintext token.
    rc_rot = _run_cli(["tools-token", "create", "primary", "--force"])
    assert rc_rot == 0
    rotated = capsys.readouterr().out.strip()
    assert rotated != plaintext
    assert len(rotated) >= 32

    # List never exposes plaintext token or sha256 hash.
    rc_list = _run_cli(["tools-token", "list", "--json"])
    assert rc_list == 0
    list_out = capsys.readouterr().out
    assert plaintext not in list_out
    assert rotated not in list_out
    assert "sha256" not in list_out
    entries = json.loads(list_out)
    assert len(entries) == 1
    assert entries[0]["host_id"] == "primary"
    assert entries[0]["revoked"] is False

    # Revoke marks token revoked immediately.
    rc_rev = _run_cli(["tools-token", "revoke", "primary"])
    assert rc_rev == 0
    assert "Revoked" in capsys.readouterr().out

    rc_list2 = _run_cli(["tools-token", "list", "--json"])
    assert rc_list2 == 0
    entries2 = json.loads(capsys.readouterr().out)
    assert entries2[0]["revoked"] is True


@pytest.mark.parametrize(
    ("payload", "expected_fragment"),
    [
        ({"expires_at": time.time() + 3600}, "access_token"),
        ({"access_token": "   ", "expires_at": time.time() + 3600}, "access_token"),
        ({"access_token": "tok-ok", "expires_at": "not-a-timestamp"}, "expires_at"),
        ({"access_token": "tok-ok", "expires_at": float("nan")}, "expires_at"),
        ({"access_token": "tok-ok", "expires_at": -10}, "expires_at"),
    ],
)
def test_pair_handles_missing_access_token_or_invalid_expires_at_cleanly(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    payload: dict[str, Any],
    expected_fragment: str,
) -> None:
    hermes_home = tmp_path / "hermes_home"
    monkeypatch.setenv("HERMES_HOME", str(hermes_home))
    monkeypatch.setattr(t3_cli, "load_config", dict)
    monkeypatch.setattr(sys, "stdin", _FakeStdin("one-time-code-xyz\n", tty=False))

    async def fake_exchange(url: str, code: str, client_label: str = "hermes", **kw: Any) -> dict[str, Any]:
        return payload

    monkeypatch.setattr(t3_cli, "exchange_pairing_code", fake_exchange)

    rc = _run_cli(["pair", "--url", "http://127.0.0.1:3773"])
    assert rc == 1
    captured = capsys.readouterr()
    assert expected_fragment in captured.err
    assert "Error:" in captured.err


def test_status_scrubs_url_userinfo_in_peer_urls(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    hermes_home = tmp_path / "hermes_home"
    monkeypatch.setenv("HERMES_HOME", str(hermes_home))
    monkeypatch.setattr(
        t3_cli,
        "load_config",
        lambda: {
            "t3_provider": {
                "primary_url": "http://127.0.0.1:3773",
                "local_host_alias": "primary",
            }
        },
    )
    store = T3ClientTokenStore(hermes_home=hermes_home)
    store.save(
        "primary",
        T3TokenRecord(
            access_token="tok-primary",
            expires_at=time.time() + 3600,
            environment_id="env-primary",
            base_url="http://127.0.0.1:3773",
        ),
    )
    monkeypatch.setattr(
        t3_cli,
        "T3RpcClient",
        lambda url, *, access_token, **kw: _StubRpcClient(
            url,
            access_token=access_token,
            settings={"hiddenThreadTags": ["hermes-managed"]},
            peers=[
                {
                    "environmentId": "env-peer-sec",
                    "label": "peer-sec",
                    "status": "connected",
                    "urls": [
                        "https://alice:super-secret-pw@t3-peer.example.internal:8443/rpc",
                        {"url": "https://bob:another-secret@t3-peer-2.example.internal"},
                    ],
                }
            ],
        ),
    )

    rc = _run_cli(["status", "--json"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "super-secret-pw" not in out
    assert "another-secret" not in out
    assert "alice" not in out
    assert "bob" not in out
    data = json.loads(out)
    assert data["peers"][0]["urls"] == [
        "https://t3-peer.example.internal:8443/rpc",
        {"url": "https://t3-peer-2.example.internal"},
    ]


from agent.transports.hermes_tools_http import SESSION_TOOL_ORDER

_ELEVEN = list(SESSION_TOOL_ORDER)


def _patch_live_and_cli_config(monkeypatch: pytest.MonkeyPatch, raw: dict[str, Any]) -> None:
    monkeypatch.setattr(t3_cli, "load_config", lambda: raw)
    import hermes_cli.config as hermes_config

    monkeypatch.setattr(hermes_config, "load_config", lambda: raw)


def _tools_store(hermes_home: Path) -> Path:
    return hermes_home / "plugin-data" / "t3-provider" / "hermes-tools-tokens.json"


def _read_host_row(hermes_home: Path, host_id: str) -> dict[str, Any]:
    data = json.loads(_tools_store(hermes_home).read_text(encoding="utf-8"))
    if isinstance(data.get("hosts"), dict) and "sha256" not in data["hosts"]:
        data = data["hosts"]
    row = data[host_id]
    assert isinstance(row, dict)
    return row


def _local_primary_config() -> dict[str, Any]:
    return {
        "t3_provider": {
            "primary_url": "http://127.0.0.1:3773",
            "local_host_alias": "primary",
        }
    }


def test_allow_session_leases_refuses_non_local_and_writes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    hermes_home = tmp_path / "hermes_home"
    monkeypatch.setenv("HERMES_HOME", str(hermes_home))
    raw = {
        "t3_provider": {
            "primary_url": "http://192.0.2.1:3773",
            "local_host_alias": "primary",
            "hosts": {"peer": {"url": "http://127.0.0.1:3773", "local": False}},
        }
    }
    _patch_live_and_cli_config(monkeypatch, raw)
    store = _tools_store(hermes_home)
    store.parent.mkdir(parents=True)
    store.write_text("{}\n", encoding="utf-8")
    before = store.read_bytes()

    rc_peer = _run_cli(["tools-token", "create", "peer", "--allow-session-leases"])
    captured = capsys.readouterr()
    assert rc_peer != 0
    assert "session leases require a local host" in captured.err
    assert store.read_bytes() == before

    rc_unknown = _run_cli(["tools-token", "create", "unknown-host", "--allow-session-leases"])
    captured = capsys.readouterr()
    assert rc_unknown != 0
    assert "session leases require a local host" in captured.err
    assert store.read_bytes() == before


def test_tools_token_refuses_stdio_host(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    hermes_home = tmp_path / "hermes_home"
    monkeypatch.setenv("HERMES_HOME", str(hermes_home))
    _patch_live_and_cli_config(monkeypatch, _local_primary_config())

    rc_create = _run_cli(["tools-token", "create", "stdio"])
    assert rc_create != 0
    assert "stdio" in capsys.readouterr().err
    assert not _tools_store(hermes_home).exists()

    rc_update = _run_cli(["tools-token", "update", "stdio", "--no-allow-session-leases"])
    assert rc_update != 0
    assert "stdio" in capsys.readouterr().err
    assert not _tools_store(hermes_home).exists()


def test_create_allow_session_leases_stores_eleven_tools_and_audits_without_plaintext(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture,
) -> None:
    hermes_home = tmp_path / "hermes_home"
    monkeypatch.setenv("HERMES_HOME", str(hermes_home))
    _patch_live_and_cli_config(monkeypatch, _local_primary_config())

    with caplog.at_level(logging.INFO, logger="hermes.tools_http.audit"):
        rc = _run_cli(["tools-token", "create", "primary", "--allow-session-leases"])
    assert rc == 0
    captured = capsys.readouterr()
    plaintext = captured.out.strip()
    assert plaintext
    assert plaintext not in captured.err
    row = _read_host_row(hermes_home, "primary")
    assert row["local"] is True
    assert row["allow_session_leases"] is True
    assert row["session_allowed_tools"] == _ELEVEN
    assert plaintext not in _tools_store(hermes_home).read_text(encoding="utf-8")
    assert "sha256" in row
    assert "token_create" in caplog.text
    assert plaintext not in caplog.text

    sibling = {
        "t3_provider": {
            "primary_url": "http://127.0.0.1:3773",
            "local_host_alias": "primary",
            "hosts": {"sibling": {"url": "http://127.0.0.1:3999", "local": True}},
        }
    }
    _patch_live_and_cli_config(monkeypatch, sibling)
    rc_sib = _run_cli(["tools-token", "create", "sibling", "--allow-session-leases"])
    assert rc_sib == 0
    capsys.readouterr()
    sib_row = _read_host_row(hermes_home, "sibling")
    assert sib_row["local"] is True
    assert sib_row["allow_session_leases"] is True
    assert sib_row["session_allowed_tools"] == _ELEVEN


def test_session_tools_subset_is_canonical_and_unknown_names_do_not_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    hermes_home = tmp_path / "hermes_home"
    monkeypatch.setenv("HERMES_HOME", str(hermes_home))
    _patch_live_and_cli_config(monkeypatch, _local_primary_config())

    rc = _run_cli(
        ["tools-token", "create", "primary", "--allow-session-leases", "--session-tools", "todo_list,memory,memory"]
    )
    assert rc == 0
    capsys.readouterr()
    row = _read_host_row(hermes_home, "primary")
    assert row["session_allowed_tools"] == ["memory", "todo_list"]
    before = _tools_store(hermes_home).read_bytes()

    rc_unknown = _run_cli(
        ["tools-token", "create", "other", "--allow-session-leases", "--session-tools", "no_such_tool"]
    )
    assert rc_unknown != 0
    capsys.readouterr()
    assert _tools_store(hermes_home).read_bytes() == before
    assert "other" not in json.loads(_tools_store(hermes_home).read_text(encoding="utf-8"))

    rc_empty = _run_cli(
        ["tools-token", "create", "other", "--allow-session-leases", "--session-tools", ","]
    )
    assert rc_empty != 0
    capsys.readouterr()
    assert _tools_store(hermes_home).read_bytes() == before


def test_update_allow_session_leases_fills_empty_tool_list_and_rollback_keeps_hash(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    hermes_home = tmp_path / "hermes_home"
    monkeypatch.setenv("HERMES_HOME", str(hermes_home))
    _patch_live_and_cli_config(monkeypatch, _local_primary_config())

    rc = _run_cli(["tools-token", "create", "primary"])
    assert rc == 0
    created = capsys.readouterr().out.strip()
    row = _read_host_row(hermes_home, "primary")
    digest = row["sha256"]
    assert row["session_allowed_tools"] == []
    assert row["allow_session_leases"] is False

    rc_upd = _run_cli(["tools-token", "update", "primary", "--allow-session-leases"])
    assert rc_upd == 0
    updated_out = capsys.readouterr().out
    assert created not in updated_out
    row = _read_host_row(hermes_home, "primary")
    assert row["allow_session_leases"] is True
    assert row["session_allowed_tools"] == _ELEVEN
    assert row["sha256"] == digest
    assert row["local"] is True

    rc_off = _run_cli(["tools-token", "update", "primary", "--no-allow-session-leases"])
    assert rc_off == 0
    capsys.readouterr()
    row = _read_host_row(hermes_home, "primary")
    assert row["allow_session_leases"] is False
    assert row["sha256"] == digest

    remote = {
        "t3_provider": {
            "primary_url": "http://192.0.2.1:3773",
            "local_host_alias": "primary",
            "hosts": {"peer": {"url": "http://127.0.0.1:3999", "local": False}},
        }
    }
    _patch_live_and_cli_config(monkeypatch, remote)
    rc_peer = _run_cli(["tools-token", "create", "peer"])
    assert rc_peer == 0
    capsys.readouterr()
    peer = _read_host_row(hermes_home, "peer")
    peer_digest = peer["sha256"]
    rc_peer_off = _run_cli(["tools-token", "update", "peer", "--no-allow-session-leases"])
    assert rc_peer_off == 0
    capsys.readouterr()
    peer = _read_host_row(hermes_home, "peer")
    assert peer["allow_session_leases"] is False
    assert peer["sha256"] == peer_digest

    before = _tools_store(hermes_home).read_bytes()
    rc_refuse = _run_cli(["tools-token", "update", "peer", "--allow-session-leases"])
    assert rc_refuse != 0
    assert "session leases require a local host" in capsys.readouterr().err
    assert _tools_store(hermes_home).read_bytes() == before


def test_tools_token_list_prints_lease_fields_without_secrets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    hermes_home = tmp_path / "hermes_home"
    monkeypatch.setenv("HERMES_HOME", str(hermes_home))
    _patch_live_and_cli_config(monkeypatch, _local_primary_config())
    rc = _run_cli(["tools-token", "create", "primary", "--allow-session-leases", "--session-tools", "todo_list"])
    assert rc == 0
    plaintext = capsys.readouterr().out.strip()

    rc_text = _run_cli(["tools-token", "list"])
    assert rc_text == 0
    text = capsys.readouterr().out
    for field in (
        "primary",
        "created=",
        "revoked=",
        "allowed_tools=",
        "local=",
        "allow_session_leases=",
        "session_allowed_tools=",
        "todo_list",
    ):
        assert field in text
    assert "sha256" not in text
    assert plaintext not in text

    rc_json = _run_cli(["tools-token", "list", "--json"])
    assert rc_json == 0
    raw = capsys.readouterr().out
    assert "sha256" not in raw
    assert plaintext not in raw
    entries = json.loads(raw)
    assert entries[0]["host_id"] == "primary"
    assert entries[0]["local"] is True
    assert entries[0]["allow_session_leases"] is True
    assert entries[0]["session_allowed_tools"] == ["todo_list"]
    assert "token" not in entries[0]
    assert "sha256" not in entries[0]
