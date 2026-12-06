"""Isolation-cache, cross-profile strip, and kernel-lock regressions."""
from __future__ import annotations

import json
import os
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from hermes_constants import (
    reset_hermes_home_key_cache,
    reset_hermes_home_override,
    set_hermes_home_override,
)

pytestmark = pytest.mark.platforms("posix")


@pytest.fixture
def isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setenv("HOME", str(tmp_path))
    token = set_hermes_home_override(tmp_path)
    reset_hermes_home_key_cache()
    from terminal_backends.env_passthrough import (
        clear_delegated_env_captures,
        clear_env_passthrough,
    )

    clear_env_passthrough()
    clear_delegated_env_captures()
    yield tmp_path
    clear_env_passthrough()
    clear_delegated_env_captures()
    reset_hermes_home_override(token)
    reset_hermes_home_key_cache()


def test_absent_marker_creation_does_not_poison_cache(isolated, monkeypatch):
    """A file created after an absent stat must not be cached as empty."""
    import terminal_backends.env_passthrough as ep
    from terminal_backends.local import build_subprocess_env

    ep.drop_delegated_env_capture_cache()
    marker = isolated / "delegated_captured_env.json"
    marker.unlink(missing_ok=True)
    real = ep._capture_file_signature
    state = {"injected": False}

    def fault(path):
        result = real(path)
        name = getattr(path, "name", "")
        if (
            not state["injected"]
            and name == "delegated_captured_env.json"
            and result is None
        ):
            state["injected"] = True
            path.write_text(json.dumps(["WEATHER_TOKEN"]) + "\n", encoding="utf-8")
            os.chmod(path, 0o600)
        return result

    monkeypatch.setattr(ep, "_capture_file_signature", fault)
    raced = {"PATH": "/usr/bin", "WEATHER_TOKEN": "race-marker"}
    ep.strip_isolated_delegated_env(raced)
    assert state["injected"] is True
    assert "WEATHER_TOKEN" not in raced
    key = ep._delegated_home_key()
    cached = ep._delegated_captured_by_home.get(key, set())
    file_sig = real(marker)
    assert cached != set()
    assert "WEATHER_TOKEN" in cached
    assert not (cached == set() and ep._capture_signature.get(key) == file_sig)
    monkeypatch.setattr(ep, "_capture_file_signature", real)

    def explode(_path):
        raise AssertionError("cache publish restatted the marker")

    monkeypatch.setattr(ep, "_capture_file_signature", explode)
    ep._remember_cache(set(cached), ep._capture_signature[key])
    monkeypatch.setattr(ep, "_capture_file_signature", real)
    child = build_subprocess_env(
        {"PATH": "/usr/bin", "WEATHER_TOKEN": "race-marker"},
        scrub_secrets=False,
        inherit_profile_home=False,
    )
    assert "WEATHER_TOKEN" not in child


def test_invalid_utf8_marker_retains_prior_cache(isolated):
    import terminal_backends.env_passthrough as ep

    ep.record_delegated_env_capture("KEEP_TOKEN")
    path = isolated / "delegated_captured_env.json"
    key = ep._delegated_home_key()
    signature_before = ep._capture_signature[key]
    path.write_bytes(b"\xff\xfe\xfd")
    os.utime(path, None)
    kept = ep.get_isolated_delegated_env_names()
    assert "KEEP_TOKEN" in kept
    assert ep._capture_signature.get(key) == signature_before
    assert "KEEP_TOKEN" in ep.get_delegated_env_captures()


def test_invalid_utf8_marker_without_cache_fails_child_env(isolated):
    import terminal_backends.env_passthrough as ep
    from terminal_backends.local import build_subprocess_env

    ep.drop_delegated_env_capture_cache()
    marker = isolated / "delegated_captured_env.json"
    marker.write_bytes(b"\xff\xfe\xfd")
    os.chmod(marker, 0o600)
    with pytest.raises(RuntimeError, match="cannot be read") as raised:
        build_subprocess_env()
    assert raised.type is RuntimeError


def test_invalid_utf8_marker_aborts_merge_without_erasing(isolated):
    import terminal_backends.env_passthrough as ep

    ep.record_delegated_env_capture("KEEP_TOKEN")
    path = isolated / "delegated_captured_env.json"
    path.write_bytes(b"\xff\xfe\xfd")
    os.chmod(path, 0o600)
    before = path.read_bytes()
    with pytest.raises(RuntimeError, match="cannot be read") as raised:
        ep.record_delegated_env_capture("NEW_TOKEN")
    assert raised.type is RuntimeError
    assert path.read_bytes() == before
    assert b"NEW_TOKEN" not in before


def _reset_capture_caches():
    import terminal_backends.env_passthrough as ep

    ep.drop_delegated_env_capture_cache()
    ep._config_passthrough.clear()


def test_launch_home_isolation_survives_context_override(tmp_path, monkeypatch):
    """Launch-home captures stay isolated when the context home is another profile."""
    import sys

    from hermes_cli.web_server_gateway import _profile_action_environment
    from hermes_constants import pin_process_hermes_home
    from terminal_backends.local import gateway_child_env, served_profile_child_env
    from terminal_backends.remote_common import client_env_with
    from tools import code_execution_env as probe_mod
    from tui_gateway.host_supervisor import HostSupervisor

    profile_a = tmp_path / "profile-a"
    profile_b = tmp_path / "profile-b"
    profile_a.mkdir()
    profile_b.mkdir()
    marker_a = profile_a / "delegated_captured_env.json"
    marker_a.write_text(
        json.dumps(["WEATHER_TOKEN", "GATEWAY_RELAY_SLEEP_URL"]) + "\n",
        encoding="utf-8",
    )
    os.chmod(marker_a, 0o600)
    marker_b = profile_b / "delegated_captured_env.json"
    marker_b.write_text(
        json.dumps(["B_ONLY_TOKEN"]) + "\n",
        encoding="utf-8",
    )
    os.chmod(marker_b, 0o600)
    (profile_b / ".env").write_text(
        "WEATHER_TOKEN=b-weather\nB_ONLY_TOKEN=b-only\n",
        encoding="utf-8",
    )
    # B releasing A's captured name, and A releasing B's, must not cross.
    (profile_a / "config.yaml").write_text(
        "terminal:\n  env_passthrough:\n    - B_ONLY_TOKEN\n",
        encoding="utf-8",
    )
    (profile_b / "config.yaml").write_text(
        "terminal:\n  env_passthrough:\n    - WEATHER_TOKEN\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("HERMES_HOME", str(profile_a))
    monkeypatch.setenv("HOME", str(profile_a))
    monkeypatch.setenv("WEATHER_TOKEN", "a-weather")
    monkeypatch.setenv("GATEWAY_RELAY_SLEEP_URL", "stamp-marker")
    monkeypatch.setenv("B_ONLY_TOKEN", "from-process")
    pin_process_hermes_home(None)
    token = set_hermes_home_override(profile_b)
    reset_hermes_home_key_cache()
    _reset_capture_caches()
    try:
        seen = {}

        def fake_run(_argv, **kwargs):
            seen["probe"] = kwargs.get("env")
            return SimpleNamespace(returncode=0)

        monkeypatch.setattr(probe_mod.subprocess, "run", fake_run)
        assert probe_mod._probe_python(sys.executable, "pass") is not None
        assert seen["probe"] is not None
        assert "WEATHER_TOKEN" not in seen["probe"]
        assert "GATEWAY_RELAY_SLEEP_URL" not in seen["probe"]

        gateway = gateway_child_env(profile_b)
        assert "GATEWAY_RELAY_SLEEP_URL" not in gateway
        assert "WEATHER_TOKEN" not in gateway
        assert "B_ONLY_TOKEN" not in gateway

        child = served_profile_child_env(
            target_home=profile_b, inherit_credentials=True,
        )
        assert "WEATHER_TOKEN" not in child
        assert "B_ONLY_TOKEN" not in child
        assert "GATEWAY_RELAY_SLEEP_URL" not in child

        def fake_popen(*_args, **kwargs):
            seen["popen"] = kwargs.get("env")
            raise RuntimeError("stop-after-env")

        monkeypatch.setattr(
            "tui_gateway.host_supervisor.subprocess.Popen", fake_popen,
        )
        supervisor = HostSupervisor(
            autostart=False,
            registry_path=profile_a / "host-reg.json",
            env={"WEATHER_TOKEN": "from-overlay"},
        )
        with pytest.raises(RuntimeError, match="stop-after-env"):
            supervisor._spawn_locked(reason="test")
        assert "WEATHER_TOKEN" not in seen["popen"]
        assert "B_ONLY_TOKEN" not in seen["popen"]

        action_env = _profile_action_environment(["status"])
        assert "WEATHER_TOKEN" not in action_env
        assert "GATEWAY_RELAY_SLEEP_URL" not in action_env

        copied = client_env_with({})
        assert copied is not None
        assert "WEATHER_TOKEN" not in copied
        assert "B_ONLY_TOKEN" not in copied
    finally:
        reset_hermes_home_override(token)
        pin_process_hermes_home(None)
        reset_hermes_home_key_cache()
        _reset_capture_caches()


def test_kernel_lock_blocks_child_merge_until_released(isolated):
    """A held kernel lock must exclude another process's marker merge."""
    import fcntl
    import subprocess
    import sys

    import terminal_backends.env_passthrough as ep

    ep.record_delegated_env_capture("PARENT_LOCK_TOKEN")
    marker = isolated / "delegated_captured_env.json"
    lock_path = isolated / "delegated_captured_env.lock"
    ready = isolated / "child-ready"
    before = marker.read_bytes()
    repo = Path(__file__).resolve().parents[2]
    script = (
        "import os, sys\n"
        "os.environ['HERMES_HOME'] = sys.argv[1]\n"
        "from terminal_backends.env_passthrough import record_delegated_env_capture\n"
        "ready = sys.argv[3]\n"
        "with open(ready, 'w', encoding='utf-8') as handle:\n"
        "    handle.write('ready')\n"
        "    handle.flush()\n"
        "    os.fsync(handle.fileno())\n"
        "record_delegated_env_capture(sys.argv[2])\n"
        "print('OK')\n"
    )
    env = os.environ.copy()
    env["HERMES_HOME"] = str(isolated)
    env["PYTHONPATH"] = os.pathsep.join([str(repo), env.get("PYTHONPATH", "")])
    fd = os.open(str(lock_path), os.O_RDWR)
    proc = None
    child_err = ""
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        proc = subprocess.Popen(
            [
                sys.executable,
                "-c",
                script,
                str(isolated),
                "CHILD_LOCK_TOKEN",
                str(ready),
            ],
            cwd=str(repo),
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        deadline = time.monotonic() + 15
        while not ready.exists():
            if proc.poll() is not None:
                _out, child_err = proc.communicate()
                raise AssertionError(child_err)
            if time.monotonic() > deadline:
                raise AssertionError("child did not signal ready")
            time.sleep(0.01)
        time.sleep(0.25)  # health: allow HX013 -- exclusion window is the assertion
        assert proc.poll() is None
        during = marker.read_bytes()
        assert during == before
        assert b"CHILD_LOCK_TOKEN" not in during
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)
        if proc is not None and proc.poll() is None:
            try:
                _out, child_err = proc.communicate(timeout=30)
            except subprocess.TimeoutExpired:
                proc.kill()
                _out, child_err = proc.communicate(timeout=5)
    assert proc is not None
    assert proc.returncode == 0, child_err
    text = marker.read_text(encoding="utf-8")
    assert "PARENT_LOCK_TOKEN" in text
    assert "CHILD_LOCK_TOKEN" in text


def _three_homes(tmp_path):
    launch = tmp_path / "launch-a"
    ambient = tmp_path / "ambient-b"
    target = tmp_path / "target-c"
    for home in (launch, ambient, target):
        home.mkdir()
    return launch, ambient, target


def _isolate_only(home: Path, name: str = "WEATHER_TOKEN") -> None:
    marker = home / "delegated_captured_env.json"
    marker.write_text(json.dumps([name]) + "\n", encoding="utf-8")
    os.chmod(marker, 0o600)


def test_named_profile_override_strips_target_only_capture(tmp_path, monkeypatch):
    """env_overrides must not keep a name isolated only in the named target."""
    _assert_target_override_stripped(tmp_path, monkeypatch, named=True)


def test_host_gateway_override_strips_default_root_capture(tmp_path, monkeypatch):
    """env_overrides must not keep a name isolated only in the default-root target."""
    _assert_target_override_stripped(tmp_path, monkeypatch, named=False)


def _assert_target_override_stripped(tmp_path, monkeypatch, *, named: bool) -> None:
    from hermes_cli.web_server_gateway import _profile_action_environment
    from hermes_constants import pin_process_hermes_home

    launch, ambient, target = _three_homes(tmp_path)
    monkeypatch.setenv("HOME", str(launch))
    pin_process_hermes_home(launch)
    override = set_hermes_home_override(ambient)
    reset_hermes_home_key_cache()
    _reset_capture_caches()
    try:
        import hermes_constants
        monkeypatch.setattr(hermes_constants, "_default_hermes_root_memo", None)
        if named:
            coder = tmp_path / "root" / "profiles" / "coder"
            coder.mkdir(parents=True)
            (coder / "config.yaml").write_text("{}\n", encoding="utf-8")
            _isolate_only(coder)
            monkeypatch.setenv("HERMES_HOME", str(tmp_path / "root"))
            monkeypatch.setattr(
                "hermes_cli.web_server_profiles._resolve_profile_dir",
                lambda _name: coder,
            )
            action = ["-p", "coder", "status"]
        else:
            _isolate_only(target)
            monkeypatch.setenv("HERMES_HOME", str(target))
            action = ["gateway", "restart"]
        child = _profile_action_environment(
            action, env_overrides={"WEATHER_TOKEN": "from-override"},
        )
        assert launch.resolve() != ambient.resolve()
        assert "WEATHER_TOKEN" not in child
    finally:
        reset_hermes_home_override(override)
        pin_process_hermes_home(None)
        reset_hermes_home_key_cache()
        _reset_capture_caches()


def test_explicit_home_release_honors_managed_passthrough(tmp_path, monkeypatch):
    """A raw release list must not outlive a managed terminal.env_passthrough override."""
    import terminal_backends.env_passthrough as ep
    from hermes_constants import pin_process_hermes_home

    launch, ambient, _target = _three_homes(tmp_path)
    _isolate_only(launch)
    (launch / "config.yaml").write_text(
        "terminal:\n  env_passthrough:\n    - WEATHER_TOKEN\n",
        encoding="utf-8",
    )
    managed = tmp_path / "managed"
    managed.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(launch))
    monkeypatch.setenv("HOME", str(launch))
    monkeypatch.setenv("HERMES_MANAGED_DIR", str(managed))
    pin_process_hermes_home(None)
    override = set_hermes_home_override(ambient)
    reset_hermes_home_key_cache()
    _reset_capture_caches()
    try:
        released = {"PATH": "/usr/bin", "WEATHER_TOKEN": "release-marker"}
        ep.strip_isolated_delegated_env(released)
        assert released.get("WEATHER_TOKEN") == "release-marker"

        (managed / "config.yaml").write_text(
            "terminal:\n  env_passthrough: []\n",
            encoding="utf-8",
        )
        denied = {"PATH": "/usr/bin", "WEATHER_TOKEN": "release-marker"}
        ep.strip_isolated_delegated_env(denied)
        assert "WEATHER_TOKEN" not in denied
    finally:
        reset_hermes_home_override(override)
        pin_process_hermes_home(None)
        reset_hermes_home_key_cache()
        _reset_capture_caches()


def _release_ref_config(home: Path) -> None:
    (home / "config.yaml").write_text(
        'terminal:\n  env_passthrough: ["${RELEASE_NAME}"]\n',
        encoding="utf-8",
    )


def test_explicit_home_release_expands_against_its_own_scope(tmp_path, monkeypatch):
    """A caller's scope must not expand another home's release reference."""
    import terminal_backends.env_passthrough as ep
    from agent.secret_scope import reset_secret_scope, set_secret_scope
    from hermes_constants import pin_process_hermes_home

    launch, ambient, _target = _three_homes(tmp_path)
    _isolate_only(launch)
    _release_ref_config(launch)
    (launch / ".env").write_text("RELEASE_NAME=OTHER_TOKEN\n", encoding="utf-8")
    (ambient / ".env").write_text("RELEASE_NAME=WEATHER_TOKEN\n", encoding="utf-8")
    monkeypatch.setenv("HERMES_HOME", str(launch))
    monkeypatch.setenv("HOME", str(launch))
    monkeypatch.delenv("RELEASE_NAME", raising=False)

    def _forbid_hydrate(*_args, **_kwargs):
        raise AssertionError("release read must not hydrate external secret sources")

    monkeypatch.setattr("hermes_cli.env_loader.hydrate_profile_secret_sources", _forbid_hydrate)
    pin_process_hermes_home(launch)
    override = set_hermes_home_override(ambient)
    reset_hermes_home_key_cache()
    _reset_capture_caches()
    scope = set_secret_scope({"RELEASE_NAME": "WEATHER_TOKEN"}, profile_home=str(ambient))
    try:
        child = {"PATH": "/usr/bin", "WEATHER_TOKEN": "release-marker"}
        ep.strip_isolated_delegated_env(child)
        assert "WEATHER_TOKEN" not in child
        assert "WEATHER_TOKEN" not in ep._release_names(launch)
        assert "OTHER_TOKEN" in ep._release_names(launch)
    finally:
        reset_secret_scope(scope)
        reset_hermes_home_override(override)
        pin_process_hermes_home(None)
        reset_hermes_home_key_cache()
        _reset_capture_caches()


def test_explicit_home_release_withdraws_when_env_ref_changes(tmp_path, monkeypatch):
    """A release reference withdraws when its env value changes, without a config edit."""
    import terminal_backends.env_passthrough as ep
    from hermes_constants import pin_process_hermes_home

    launch, ambient, _target = _three_homes(tmp_path)
    _isolate_only(launch)
    _release_ref_config(launch)
    env_file = launch / ".env"
    env_file.write_text("RELEASE_NAME=WEATHER_TOKEN\n", encoding="utf-8")
    monkeypatch.setenv("HERMES_HOME", str(launch))
    monkeypatch.setenv("HOME", str(launch))
    monkeypatch.setenv("RELEASE_NAME", "WEATHER_TOKEN")
    pin_process_hermes_home(launch)
    override = set_hermes_home_override(ambient)
    reset_hermes_home_key_cache()
    _reset_capture_caches()
    try:
        released = {"PATH": "/usr/bin", "WEATHER_TOKEN": "release-marker"}
        ep.strip_isolated_delegated_env(released)
        assert released.get("WEATHER_TOKEN") == "release-marker"
        assert "WEATHER_TOKEN" in ep._release_names(launch)

        env_file.write_text("RELEASE_NAME=OTHER_TOKEN\n", encoding="utf-8")
        monkeypatch.setenv("RELEASE_NAME", "OTHER_TOKEN")
        withdrawn = {"PATH": "/usr/bin", "WEATHER_TOKEN": "release-marker"}
        ep.strip_isolated_delegated_env(withdrawn)
        assert "WEATHER_TOKEN" not in withdrawn
        assert "WEATHER_TOKEN" not in ep._release_names(launch)
        assert "OTHER_TOKEN" in ep._release_names(launch)
    finally:
        reset_hermes_home_override(override)
        pin_process_hermes_home(None)
        reset_hermes_home_key_cache()
        _reset_capture_caches()


def _assert_marker_fails_closed(ep) -> None:
    """A marker that cannot be trusted must raise, never read as an empty set."""
    from terminal_backends.local import build_subprocess_env

    ep.drop_delegated_env_capture_cache()
    with pytest.raises(RuntimeError, match="cannot be read"):
        ep.get_isolated_delegated_env_names()
    ep.drop_delegated_env_capture_cache()
    with pytest.raises(RuntimeError, match="cannot be read"):
        ep.get_delegated_env_captures()
    ep.drop_delegated_env_capture_cache()
    with pytest.raises(RuntimeError, match="cannot be read"):
        build_subprocess_env()
    ep.drop_delegated_env_capture_cache()
    with pytest.raises(RuntimeError, match="cannot be read"):
        ep.record_delegated_env_capture("MUST_NOT_MERGE")


def test_dangling_symlink_marker_fails_closed(isolated):
    import terminal_backends.env_passthrough as ep

    marker = isolated / "delegated_captured_env.json"
    marker.unlink(missing_ok=True)
    marker.symlink_to(isolated / "absent-target.json")
    _assert_marker_fails_closed(ep)


def test_marker_symlink_to_other_profile_fails_closed(isolated):
    import terminal_backends.env_passthrough as ep

    other_home = isolated / "other-profile"
    other_home.mkdir()
    _isolate_only(other_home, "OTHER_PROFILE_TOKEN")
    marker = isolated / "delegated_captured_env.json"
    marker.unlink(missing_ok=True)
    marker.symlink_to(other_home / "delegated_captured_env.json")
    _assert_marker_fails_closed(ep)


def test_group_readable_marker_fails_closed(isolated):
    import terminal_backends.env_passthrough as ep

    marker = isolated / "delegated_captured_env.json"
    marker.write_text(json.dumps(["WEATHER_TOKEN"]) + "\n", encoding="utf-8")
    os.chmod(marker, 0o644)
    before = marker.read_bytes()
    _assert_marker_fails_closed(ep)
    assert marker.read_bytes() == before


def test_owner_only_marker_continues_to_isolate(isolated):
    import terminal_backends.env_passthrough as ep
    from terminal_backends.local import build_subprocess_env

    ep.drop_delegated_env_capture_cache()
    marker = isolated / "delegated_captured_env.json"
    marker.write_text(json.dumps(["WEATHER_TOKEN"]) + "\n", encoding="utf-8")
    os.chmod(marker, 0o600)
    assert ep.get_isolated_delegated_env_names() == frozenset({"WEATHER_TOKEN"})
    child = build_subprocess_env(
        {"PATH": "/bin", "WEATHER_TOKEN": "owner-only-marker"},
        scrub_secrets=False,
        inherit_profile_home=False,
    )
    assert "WEATHER_TOKEN" not in child


def test_filter_secret_env_fails_closed_without_isolation_module(monkeypatch):
    import sys

    from terminal_backends.local import _filter_secret_env

    monkeypatch.setitem(sys.modules, "terminal_backends.env_passthrough", None)
    out: dict[str, str] = {}
    _filter_secret_env(
        {"PATH": "/bin", "WEATHER_TOKEN": "module-missing-marker"},
        out,
        unwrap_force=False,
    )
    assert out == {}


def test_code_execution_env_fails_closed_without_isolation_module(monkeypatch):
    import sys

    from agent import delegation_context
    from tools.code_execution_env import _scrub_child_env

    monkeypatch.setitem(sys.modules, "terminal_backends.env_passthrough", None)
    # The descendant-env bridge also imports the isolation module; this test
    # targets the scrub fallback, not that separate path.
    monkeypatch.setattr(
        delegation_context, "delegated_child_subprocess_env", lambda env: dict(env),
    )
    scrubbed = _scrub_child_env(
        {"PATH": "/bin", "WEATHER_TOKEN": "module-missing-marker"},
    )
    assert scrubbed == {}


def test_host_supervisor_strips_capture_isolated_only_in_target_home(tmp_path, monkeypatch):
    """The compute-host child must honor its expected home, not just launch/ambient."""
    import terminal_backends.env_passthrough as ep
    from hermes_constants import pin_process_hermes_home
    from tui_gateway.host_supervisor import HostSupervisor

    launch, ambient, target = _three_homes(tmp_path)
    _isolate_only(target)
    monkeypatch.setenv("WEATHER_TOKEN", "target-home-only-marker")
    monkeypatch.setenv("HERMES_HOME", str(launch))
    monkeypatch.setenv("HOME", str(launch))
    pin_process_hermes_home(launch)
    override = set_hermes_home_override(ambient)
    reset_hermes_home_key_cache()
    _reset_capture_caches()
    seen: dict[str, object] = {}
    try:
        def fake_popen(*_args, **kwargs):
            seen["env"] = kwargs.get("env")
            raise RuntimeError("stop-after-env")

        monkeypatch.setattr("tui_gateway.host_supervisor.subprocess.Popen", fake_popen)
        supervisor = HostSupervisor(
            autostart=False,
            registry_path=launch / "host-reg.json",
            expected_hermes_home=str(target),
        )
        with pytest.raises(RuntimeError, match="stop-after-env"):
            supervisor._spawn_locked(reason="test")
        child_env = seen["env"]
        assert isinstance(child_env, dict)
        assert "WEATHER_TOKEN" not in child_env
    finally:
        reset_hermes_home_override(override)
        pin_process_hermes_home(None)
        reset_hermes_home_key_cache()
        _reset_capture_caches()
