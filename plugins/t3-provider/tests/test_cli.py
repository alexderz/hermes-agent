"""Unit tests for `hermes t3` CLI subcommands (pair, status, tools-token)."""

from __future__ import annotations

import argparse
import io
import json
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
