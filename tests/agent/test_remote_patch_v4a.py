"""Regression tests for remote_patch argument shapes (find-and-replace and V4A)."""
from __future__ import annotations

import json

import pytest

from tools.user_device import remote_nodes as rn


def _v4a_update_and_delete(edit_path: str, delete_path: str) -> str:
    return (
        "*** Begin Patch\n"
        f"*** Update File: {edit_path}\n"
        "@@\n"
        "-alpha\n"
        "+ALPHA\n"
        f"*** Delete File: {delete_path}\n"
        "*** End Patch\n"
    )


def test_remote_patch_mcp_schema_requires_only_machine():
    specs = {name: params for name, _desc, params in rn.tool_specs()}
    schema = specs["remote_patch"]
    assert schema["required"] == ["machine"]
    assert "path" in schema["properties"]
    assert "patch" in schema["properties"]
    desc = {name: description for name, description, _params in rn.tool_specs()}["remote_patch"]
    assert "old_string" in desc and "patch alone" in desc
    assert "Pass machine and path" not in desc


def test_remote_patch_replace_and_v4a_end_to_end(tmp_path, monkeypatch):
    monkeypatch.setenv("TERMINAL_ENV", "local")
    monkeypatch.setenv("TERMINAL_CWD", str(tmp_path))
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / ".hermes"))

    replaced = tmp_path / "replace.txt"
    replaced.write_text("hello\n", encoding="utf-8")
    replace_args = rn.prepare_remote_arguments(
        "remote_patch",
        {"machine": "gpu-node", "path": str(replaced), "old_string": "hello", "new_string": "hi"},
    )
    replace_result, _ = rn._dispatch_patch("remote_patch", replace_args, "remote-patch-task")
    assert not json.loads(replace_result).get("error")
    assert replaced.read_text(encoding="utf-8") == "hi\n"

    edited = tmp_path / "edit.txt"
    edited.write_text("alpha\nbeta\n", encoding="utf-8")
    doomed = tmp_path / "delete.txt"
    doomed.write_text("remove me\n", encoding="utf-8")
    v4a_args = rn.prepare_remote_arguments(
        "remote_patch",
        {"machine": "gpu-node", "patch": _v4a_update_and_delete(str(edited), str(doomed))},
    )
    assert v4a_args["path"] is None
    v4a_result, _ = rn._dispatch_patch("remote_patch", v4a_args, "remote-patch-task")
    assert not json.loads(v4a_result).get("error")
    assert edited.read_text(encoding="utf-8") == "ALPHA\nbeta\n"
    assert not doomed.exists()


def test_remote_patch_v4a_mode_strips_stray_path(tmp_path, monkeypatch):
    monkeypatch.setenv("TERMINAL_ENV", "local")
    monkeypatch.setenv("TERMINAL_CWD", str(tmp_path))
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / ".hermes"))

    edited = tmp_path / "edit.txt"
    edited.write_text("alpha\nbeta\n", encoding="utf-8")
    unused = tmp_path / "unused.txt"
    unused.write_text("untouched\n", encoding="utf-8")
    patch = (
        "*** Begin Patch\n"
        f"*** Update File: {edited}\n"
        "@@\n"
        "-alpha\n"
        "+ALPHA\n"
        "*** End Patch\n"
    )
    args = rn.prepare_remote_arguments(
        "remote_patch",
        {"machine": "gpu-node", "mode": "v4a", "path": str(unused), "patch": patch},
    )
    assert args["path"] is None
    assert args["old_string"] is None
    assert args["new_string"] is None
    assert args["replace_all"] is False
    assert args["mode"] == "v4a"
    assert args["patch"] == patch

    result, _ = rn._dispatch_patch("remote_patch", args, "remote-patch-task")
    parsed = json.loads(result)
    assert not parsed.get("error")
    assert edited.read_text(encoding="utf-8") == "ALPHA\nbeta\n"
    assert unused.read_text(encoding="utf-8") == "untouched\n"
    assert "unused.txt" not in result
    assert str(unused) not in (parsed.get("files_modified") or [])


def test_remote_patch_replace_mode_strips_stray_patch(tmp_path, monkeypatch):
    monkeypatch.setenv("TERMINAL_ENV", "local")
    monkeypatch.setenv("TERMINAL_CWD", str(tmp_path))
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / ".hermes"))

    target = tmp_path / "target.txt"
    target.write_text("alpha\n", encoding="utf-8")
    other = tmp_path / "other.txt"
    other.write_text("keep\n", encoding="utf-8")
    stray_patch = (
        "*** Begin Patch\n"
        f"*** Delete File: {other}\n"
        "*** End Patch\n"
    )
    args = rn.prepare_remote_arguments(
        "remote_patch",
        {
            "machine": "gpu-node",
            "mode": "replace",
            "path": str(target),
            "old_string": "alpha",
            "new_string": "beta",
            "patch": stray_patch,
        },
    )
    assert args["patch"] is None
    assert args["mode"] == "replace"

    result, _ = rn._dispatch_patch("remote_patch", args, "remote-patch-task")
    parsed = json.loads(result)
    assert not parsed.get("error")
    assert target.read_text(encoding="utf-8") == "beta\n"
    assert other.read_text(encoding="utf-8") == "keep\n"


@pytest.mark.parametrize(
    "args,match",
    [
        (
            {"machine": "gpu-node", "path": "file.txt", "old_string": "a", "new_string": "b", "patch": "p"},
            "Ambiguous remote_patch arguments",
        ),
        (
            {"machine": "gpu-node", "path": "file.txt", "patch": "*** Begin Patch\n*** End Patch\n"},
            "Ambiguous remote_patch arguments",
        ),
        (
            {"machine": "gpu-node", "old_string": "a", "new_string": "b"},
            "requires a non-empty path",
        ),
        (
            {"machine": "gpu-node", "path": "", "old_string": "a", "new_string": "b"},
            "requires a non-empty path",
        ),
        (
            {"machine": "gpu-node", "path": "file.txt", "old_string": "a"},
            "requires old_string and new_string",
        ),
        (
            {"machine": "gpu-node"},
            "patch takes one of two shapes",
        ),
        (
            {"machine": "gpu-node", "mode": "v4a", "path": "file.txt", "old_string": "a", "new_string": "b"},
            "patch takes one of two shapes",
        ),
        (
            {"machine": "gpu-node", "mode": "replace", "patch": "*** Begin Patch\n*** End Patch\n"},
            "requires a non-empty path",
        ),
    ],
)
def test_remote_patch_rejects_invalid_shapes(args, match):
    with pytest.raises(rn.RemoteToolError, match=match):
        rn.prepare_remote_arguments("remote_patch", args)


def test_remote_patch_mode_disambiguates_mixed_shape():
    args = rn.prepare_remote_arguments(
        "remote_patch",
        {
            "machine": "gpu-node",
            "mode": "v4a",
            "path": "unused.txt",
            "patch": "*** Begin Patch\n*** End Patch\n",
        },
    )
    assert args["mode"] == "v4a"
    replace_args = rn.prepare_remote_arguments(
        "remote_patch",
        {
            "machine": "gpu-node",
            "mode": "replace",
            "path": "file.txt",
            "old_string": "a",
            "new_string": "b",
            "patch": "*** Begin Patch\n*** End Patch\n",
        },
    )
    assert replace_args["mode"] == "replace"


def _v4a_single_update(path: str) -> str:
    return (
        "*** Begin Patch\n"
        f"*** Update File: {path}\n"
        "@@\n"
        "-alpha\n"
        "+ALPHA\n"
        "*** End Patch\n"
    )


def _setup_remote_machine(root, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(root))
    from hermes_cli import gateway_connections as store

    key = root / "key_ed25519"
    key.write_text("dummy-key")
    key.chmod(0o600)
    known = root / "known_hosts"
    known.write_text("")
    known.chmod(0o600)
    if store.find_connection("gpu-node") is None:
        store.save_connection({
            "kind": "ssh", "label": "gpu-node", "host": "gpu-node",
            "user": "alice", "agentExec": True,
        })
    # JSON is valid YAML; avoids a bare yaml import in the pooled test venv.
    (root / "remote-nodes-policy.yaml").write_text(json.dumps({
        "version": 1,
        "profiles": {"default": {"enabled": True, "allowed_machines": ["gpu-node"]}},
        "machines": {
            "gpu-node": {
                "kind": "ssh", "trust_tier": "house_compute", "approval_mode": "ask_all",
                "allow_yolo_bypass": False, "allow_unattended": False,
                "host": "gpu-node", "port": 22, "user": "alice",
                "identity_file": str(key), "host_key_policy": "pinned",
                "known_hosts_file": str(known), "allow_tofu": False,
            },
        },
    }))


@pytest.mark.parametrize("extra", [{"mode": "v4a"}, {}])
def test_remote_patch_v4a_rejects_non_boolean_replace_all(extra):
    args = {
        "machine": "gpu-node", "replace_all": "not-a-bool",
        "patch": "*** Begin Patch\n*** End Patch\n",
    }
    args.update(extra)
    with pytest.raises(rn.RemoteToolError, match="replace_all must be a boolean"):
        rn.prepare_remote_arguments("remote_patch", args)


def test_dispatch_remote_patch_v4a_policy_blocked_before_transport(tmp_path, monkeypatch):
    _setup_remote_machine(tmp_path, monkeypatch)
    from tools.user_device import remote_policy as rp

    (tmp_path / "config.yaml").write_text(json.dumps({
        "approvals": {"tools": {"remote_patch(mode=v4a)": "deny"}},
    }))
    calls = []

    def fake_ssh(tool_name, machine_id, policy, entry, args, *, session_id):
        calls.append((tool_name, machine_id, args))
        return json.dumps({"success": True, "result": "ok"})

    monkeypatch.setattr(rn, "_run_remote_ssh", fake_ssh)
    monkeypatch.setattr(rp, "verify_ssh_drift", lambda machine: {"ok": True})

    edited = tmp_path / "edit.txt"
    edited.write_text("alpha\n", encoding="utf-8")
    v4a_patch = _v4a_single_update(str(edited))

    with rp.remote_node_scope(caller_kind="operator", profile_home=tmp_path):
        explicit = json.loads(rn.dispatch_remote_tool(
            "remote_patch",
            {"machine": "gpu-node", "mode": "v4a", "patch": v4a_patch},
            session_id="s1",
        ))
        inferred = json.loads(rn.dispatch_remote_tool(
            "remote_patch",
            {"machine": "gpu-node", "patch": v4a_patch},
            session_id="s1",
        ))
        replace = json.loads(rn.dispatch_remote_tool(
            "remote_patch",
            {
                "machine": "gpu-node", "path": str(edited),
                "old_string": "alpha", "new_string": "ALPHA",
            },
            session_id="s1",
        ))

    assert explicit["success"] is False
    assert explicit["error_code"] == "policy_blocked"
    assert inferred["success"] is False
    assert inferred["error_code"] == "policy_blocked"
    assert replace["success"] is True
    assert len(calls) == 1
    assert calls[0][2]["mode"] == "replace"


def test_dispatch_remote_patch_v4a_translates_mode_into_patch_tool(tmp_path, monkeypatch):
    _setup_remote_machine(tmp_path, monkeypatch)
    from tools.user_device import remote_policy as rp

    monkeypatch.setenv("TERMINAL_ENV", "local")
    monkeypatch.setenv("TERMINAL_CWD", str(tmp_path))

    def local_dispatch(tool_name, machine_id, policy, entry, args, *, session_id):
        result, _ = rn._dispatch_patch(tool_name, args, "remote-patch-task")
        return result

    monkeypatch.setattr(rn, "_run_remote_ssh", local_dispatch)
    monkeypatch.setattr(rp, "verify_ssh_drift", lambda machine: {"ok": True})

    explicit = tmp_path / "explicit.txt"
    explicit.write_text("alpha\nbeta\n", encoding="utf-8")
    inferred = tmp_path / "inferred.txt"
    inferred.write_text("alpha\nbeta\n", encoding="utf-8")

    with rp.remote_node_scope(caller_kind="operator", profile_home=tmp_path):
        explicit_result = json.loads(rn.dispatch_remote_tool(
            "remote_patch",
            {"machine": "gpu-node", "mode": "v4a", "patch": _v4a_single_update(str(explicit))},
            session_id="s1",
        ))
        inferred_result = json.loads(rn.dispatch_remote_tool(
            "remote_patch",
            {"machine": "gpu-node", "patch": _v4a_single_update(str(inferred))},
            session_id="s1",
        ))

    assert not explicit_result.get("error")
    assert not inferred_result.get("error")
    assert explicit.read_text(encoding="utf-8") == "ALPHA\nbeta\n"
    assert inferred.read_text(encoding="utf-8") == "ALPHA\nbeta\n"
