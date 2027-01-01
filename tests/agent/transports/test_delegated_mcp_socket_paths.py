"""Regression tests for Linux long AF_UNIX socket paths in StdioBridgeClient (DER-1040).

Covers:
- Real ``StdioBridgeClient`` handshake and tool dispatch on encoded paths >107 bytes
  for both ordinary and background-review callers, including multibyte UTF-8 paths
  that fit in characters while overflowing bytes, and per-process suffixed names.
- Explicit rejection paths: real ``bootstrap_rejected`` frame with empty review
  fallback and valid same-listener control; renamed real ``0o600`` oversized basename
  hitting ``errno.ENAMETOOLONG``; permission/symlink/missing/path-hygiene denials
  asserting the exact ``errno`` and reason.
- Deterministic descriptor lifetime tracking (opened ``O_DIRECTORY`` descriptors
  and client sockets on the calling thread, plus ``/proc/self/fd`` after listener
  teardown) including a delayed-``_demux`` control with no sleeps.
- Short Linux paths and non-Linux platforms skip the ``O_DIRECTORY`` alias path.
"""

from __future__ import annotations

import errno
import json
import os
import shutil
import socket
import stat
import sys
import tempfile
import threading
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent.transports import delegated_mcp_uds as uds
from agent.transports import hermes_tools_mcp_server as server_mod
from tests.agent.transports.test_background_review_mcp import (
    _OperatorAgent,
    _ReviewAgent,
    _close_bridge_client,
    _names,
    _read_frames,
    _review_lease_ctx,
)
from tests.agent.transports.test_background_review_mcp import (
    isolated_review_env as _isolated_review_env,
)
from tools.skill_provenance import BACKGROUND_REVIEW

_LINUX_ONLY = pytest.mark.skipif(
    not sys.platform.startswith("linux"),
    reason="Linux AF_UNIX sun_path alias",
)


@pytest.fixture
def review_env(request: pytest.FixtureRequest):
    return request.getfixturevalue("_isolated_review_env")


def _long_home(char: str = "a", min_bytes: int = 118) -> Path:
    base = Path(tempfile.mkdtemp(prefix="hmr-", dir="/tmp"))
    try:
        tail = len(os.fsencode(str(base / "x" / "run" / "delegated-mcp" / "bridge.sock"))) - 1
        char_bytes = len(char.encode("utf-8"))
        repeats = (max(1, min_bytes - tail) + char_bytes - 1) // char_bytes
        home = base / (char * repeats)
        home.mkdir(parents=True, mode=0o700, exist_ok=True)
        return home
    except Exception:
        shutil.rmtree(base, ignore_errors=True)
        raise


def _listen_raw(sock_path: Path, *, dir_mode: int = 0o700, sock_mode: int = 0o600) -> socket.socket:
    sock_path.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(sock_path.parent, dir_mode)
    dir_fd = os.open(
        os.fspath(sock_path.parent),
        os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC,
    )
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    prev_umask = os.umask((~sock_mode) & 0o777)
    try:
        sock.bind(f"/proc/self/fd/{dir_fd}/{sock_path.name}")
        sock.listen(4)
        st = os.lstat(sock_path.name, dir_fd=dir_fd)
        assert stat.S_IMODE(st.st_mode) == sock_mode
        return sock
    except Exception:
        sock.close()
        raise
    finally:
        os.umask(prev_umask)
        os.close(dir_fd)


def _open_socket_or_dir_fds() -> dict[int, str]:
    """Snapshot open socket and directory fds (ignoring unrelated cached DB files like state.db)."""
    result: dict[int, str] = {}
    for entry in os.listdir("/proc/self/fd"):
        try:
            fd = int(entry)
            target = os.readlink(f"/proc/self/fd/{fd}")
            if target.startswith("socket:") or stat.S_ISDIR(os.fstat(fd).st_mode):
                result[fd] = target
        except OSError:
            continue
    return result


@contextmanager
def _track_client_fds(monkeypatch):
    """Track O_DIRECTORY opens and client sockets created on the calling thread."""
    owner_tid = threading.get_ident()
    orig_open = os.open
    orig_close = os.close
    orig_socket = socket.socket

    dir_opens = 0
    open_dir_fds: set[int] = set()
    created_socks: list[socket.socket] = []
    closed_socks: set[int] = set()

    class _TrackedSocket(orig_socket):
        def close(self) -> None:
            closed_socks.add(id(self))
            super().close()

    def _spy_open(path, flags, *args, **kwargs):
        nonlocal dir_opens
        fd = orig_open(path, flags, *args, **kwargs)
        if threading.get_ident() == owner_tid and (flags & getattr(os, "O_DIRECTORY", 0)):
            dir_opens += 1
            open_dir_fds.add(fd)
        return fd

    def _spy_close(fd: int) -> None:
        open_dir_fds.discard(fd)
        orig_close(fd)

    def _spy_socket(*args, **kwargs):
        if threading.get_ident() == owner_tid:
            sock = _TrackedSocket(*args, **kwargs)
            created_socks.append(sock)
            return sock
        return orig_socket(*args, **kwargs)

    tracker = SimpleNamespace(
        open_dir_fds=open_dir_fds,
        created_socks=created_socks,
        closed_socks=closed_socks,
    )
    tracker.dir_open_count = lambda: dir_opens
    tracker.leaked_dir_fds = lambda: set(open_dir_fds)
    tracker.leaked_socks = lambda: {sock for sock in created_socks if id(sock) not in closed_socks}

    monkeypatch.setattr(os, "open", _spy_open)
    monkeypatch.setattr(os, "close", _spy_close)
    monkeypatch.setattr(uds.socket, "socket", _spy_socket)
    try:
        yield tracker
    finally:
        monkeypatch.setattr(uds.socket, "socket", orig_socket)
        monkeypatch.setattr(os, "close", orig_close)
        monkeypatch.setattr(os, "open", orig_open)


def _release_all_listeners() -> None:
    while uds._refs > 0:
        uds.release_listener()


def _make_agent(session_id: str, *, is_review: bool):
    if is_review:
        return _ReviewAgent(
            session_id,
            parent=_OperatorAgent(session_id),
            review_tools=frozenset({"skills_list"}),
        )
    return _OperatorAgent(session_id)


@_LINUX_ONLY
@pytest.mark.parametrize(
    "mode,is_review",
    [
        ("ascii", True),
        ("ascii", False),
        ("utf8", True),
        ("utf8", False),
        ("suffix", True),
    ],
)
def test_stdio_client_connects_on_long_path_and_suffix(
    review_env, monkeypatch, mode, is_review,
):
    """Real handshake and tool call succeed on >107-byte ASCII, multibyte, and suffixed paths."""
    home = _long_home("é" if mode == "utf8" else "a")
    sock_path = home / "run" / "delegated-mcp" / "bridge.sock"
    assert len(os.fsencode(str(sock_path))) > 107
    if mode == "utf8":
        assert len(str(sock_path)) < 107

    occupant = _listen_raw(sock_path) if mode == "suffix" else None
    monkeypatch.setattr(uds, "_BOUND_NAME", None)
    monkeypatch.setattr(uds, "bridge_path", lambda: sock_path)
    if not is_review:
        monkeypatch.setattr(
            uds,
            "_invoke_session_tool",
            lambda *a, **kw: json.dumps({"ordinary_ok": True}),
        )

    agent = _make_agent(f"sess-lp-{mode}-{is_review}", is_review=is_review)
    client = uds.StdioBridgeClient()
    try:
        fds_before_listener = _open_socket_or_dir_fds()
        assert uds.acquire_listener() is True
        assert uds._runtime is not None
        actual = uds._runtime.path
        assert len(os.fsencode(str(actual))) > 107
        if mode == "suffix":
            assert actual.name != "bridge.sock"
            assert actual.name.startswith("bridge-") and actual.name.endswith(".sock")
        else:
            assert actual.name == "bridge.sock"

        secret = uds.register_child(agent)
        origin = BACKGROUND_REVIEW if is_review else "assistant_tool"
        with _review_lease_ctx(agent, cwd=review_env.proj, origin=origin):
            monkeypatch.setenv(uds.SOCKET_ENV, str(actual))
            monkeypatch.setenv(uds.BOOTSTRAP_ENV, secret)
            with _track_client_fds(monkeypatch) as tracker:
                assert client.connect(2.0, background_review=is_review) is True
                assert client.background_review is is_review
                assert tracker.dir_open_count() == 1
                assert tracker.leaked_dir_fds() == set()

                tool_name = "skills_list" if is_review else "todo_list"
                parsed = json.loads(client.tool_call(tool_name, {}, timeout=5.0))
                if is_review:
                    assert "error" not in parsed
                else:
                    assert parsed == {"ordinary_ok": True}

                client.close()
                assert tracker.leaked_dir_fds() == set()
                assert tracker.leaked_socks() == set()

        uds.unregister_child(agent)
        _release_all_listeners()
        assert _open_socket_or_dir_fds() == fds_before_listener
    finally:
        client.close()
        uds.unregister_child(agent)
        _release_all_listeners()
        if occupant is not None:
            occupant.close()
        shutil.rmtree(home.parent, ignore_errors=True)


@_LINUX_ONLY
def test_delayed_demux_reap_keeps_client_and_dir_fds_closed_synchronously(
    review_env, monkeypatch,
):
    """Client socket and dir_fd close synchronously even while _demux holds conn.sock."""
    home = _long_home("d")
    sock_path = home / "run" / "delegated-mcp" / "bridge.sock"
    monkeypatch.setattr(uds, "_BOUND_NAME", None)
    monkeypatch.setattr(uds, "bridge_path", lambda: sock_path)

    hold_demux = threading.Event()
    demux_paused = threading.Event()
    release_demux = threading.Event()
    orig_read_conn = uds._read_conn

    def _gated_read_conn(conn):
        if hold_demux.is_set() and not demux_paused.is_set():
            demux_paused.set()
            release_demux.wait(timeout=5.0)
        return orig_read_conn(conn)

    monkeypatch.setattr(uds, "_read_conn", _gated_read_conn)
    agent = _make_agent("sess-lp-delayed-demux", is_review=True)
    client = uds.StdioBridgeClient()
    try:
        fds_before_listener = _open_socket_or_dir_fds()
        assert uds.acquire_listener() is True
        actual = uds._runtime.path
        fds_after_listen = _open_socket_or_dir_fds()
        secret = uds.register_child(agent)
        with _review_lease_ctx(agent, cwd=review_env.proj):
            monkeypatch.setenv(uds.SOCKET_ENV, str(actual))
            monkeypatch.setenv(uds.BOOTSTRAP_ENV, secret)
            with _track_client_fds(monkeypatch) as tracker:
                assert client.connect(2.0, background_review=True) is True
                assert "error" not in json.loads(client.tool_call("skills_list", {}, timeout=5.0))
                hold_demux.set()
                client.close()
                assert demux_paused.wait(timeout=2.0)
                uds.unregister_child(agent)
                # Both client-side fds are already closed while _demux still holds conn.sock.
                assert tracker.dir_open_count() == 1
                assert tracker.leaked_dir_fds() == set()
                assert tracker.leaked_socks() == set()
                assert len(_open_socket_or_dir_fds()) > len(fds_after_listen)
        release_demux.set()
        _release_all_listeners()
        assert _open_socket_or_dir_fds() == fds_before_listener
    finally:
        release_demux.set()
        client.close()
        uds.unregister_child(agent)
        _release_all_listeners()
        shutil.rmtree(home.parent, ignore_errors=True)


@_LINUX_ONLY
def test_long_path_bad_bootstrap_rejects_explicitly_and_valid_control_succeeds(
    review_env, monkeypatch,
):
    """Real listener returns bootstrap_rejected on wrong secret, empty fallback, valid control passes."""
    home = _long_home("b")
    sock_path = home / "run" / "delegated-mcp" / "bridge.sock"
    assert len(os.fsencode(str(sock_path))) > 107
    monkeypatch.setattr(uds, "_BOUND_NAME", None)
    monkeypatch.setattr(uds, "bridge_path", lambda: sock_path)

    agent = _make_agent("sess-lp-bootstrap", is_review=True)
    client = uds.StdioBridgeClient()
    try:
        fds_before_listener = _open_socket_or_dir_fds()
        assert uds.acquire_listener() is True
        actual = uds._runtime.path
        secret = uds.register_child(agent)

        with _review_lease_ctx(agent, cwd=review_env.proj):
            # 1. Explicit protocol error frame on the real long-path listener.
            raw_sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            raw_sock.settimeout(2.0)
            try:
                uds._connect_unix_socket(raw_sock, str(actual))
                hello = {
                    "type": "hello",
                    "bootstrap": "wrong-secret",
                    "pid": os.getpid(),
                    "background_review": True,
                }
                raw_sock.sendall((json.dumps(hello) + "\n").encode("utf-8"))
                frames, _ = _read_frames(raw_sock, b"", 1, timeout=2.0)
                assert frames == [{
                    "type": "error",
                    "id": None,
                    "code": "bootstrap_rejected",
                    "message": "bootstrap_rejected",
                }]
            finally:
                raw_sock.close()

            # 2. StdioBridgeClient and --background-review server fail closed with zero leaks.
            monkeypatch.setenv(uds.SOCKET_ENV, str(actual))
            monkeypatch.setenv(uds.BOOTSTRAP_ENV, "wrong-secret")
            with _track_client_fds(monkeypatch) as tracker:
                bad_client = uds.StdioBridgeClient()
                assert bad_client.connect(2.0, background_review=True) is False
                assert bad_client.background_review is False
                assert bad_client.background_review_tools == ()
                bad_client.close()
                assert tracker.dir_open_count() == 1
                assert tracker.leaked_dir_fds() == set()
                assert tracker.leaked_socks() == set()

                _close_bridge_client()
                assert _names(server_mod._build_server(background_review=True)) == []
                _close_bridge_client()
                assert tracker.dir_open_count() == 2
                assert tracker.leaked_dir_fds() == set()
                assert tracker.leaked_socks() == set()

            # 3. Valid control succeeds on the very same listener.
            monkeypatch.setenv(uds.BOOTSTRAP_ENV, secret)
            with _track_client_fds(monkeypatch) as tracker:
                assert client.connect(2.0, background_review=True) is True
                assert client.background_review is True
                assert client.background_review_tools == ("skills_list",)
                assert "error" not in json.loads(client.tool_call("skills_list", {}, timeout=5.0))
                client.close()
                assert tracker.dir_open_count() == 1
                assert tracker.leaked_dir_fds() == set()
                assert tracker.leaked_socks() == set()

        uds.unregister_child(agent)
        _release_all_listeners()
        assert _open_socket_or_dir_fds() == fds_before_listener
    finally:
        _close_bridge_client()
        client.close()
        uds.unregister_child(agent)
        _release_all_listeners()
        shutil.rmtree(home.parent, ignore_errors=True)


@_LINUX_ONLY
def test_long_path_oversized_basename_raises_enametoolong(review_env, monkeypatch):
    """A real 0o600 socket renamed to an oversized basename hits ENAMETOOLONG, not ENOENT."""
    home = _long_home("o")
    sock_dir = home / "run" / "delegated-mcp"
    short_path = sock_dir / "s.sock"
    long_path = sock_dir / ("b" * 100 + ".sock")
    bound_sock = _listen_raw(short_path, dir_mode=0o700, sock_mode=0o600)
    client = uds.StdioBridgeClient()
    try:
        os.rename(short_path, long_path)
        st = os.lstat(long_path)
        assert stat.S_ISSOCK(st.st_mode)
        assert st.st_uid == os.geteuid()
        assert stat.S_IMODE(st.st_mode) == 0o600

        with _track_client_fds(monkeypatch) as tracker:
            raw_sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            try:
                with pytest.raises(OSError) as exc_info:
                    uds._connect_unix_socket(raw_sock, str(long_path))
                assert exc_info.value.errno == errno.ENAMETOOLONG
                assert "Socket basename too long" in str(exc_info.value)
            finally:
                raw_sock.close()
            assert tracker.dir_open_count() == 1
            assert tracker.leaked_dir_fds() == set()
            assert tracker.leaked_socks() == set()

            monkeypatch.setenv(uds.SOCKET_ENV, str(long_path))
            monkeypatch.setenv(uds.BOOTSTRAP_ENV, "unused-secret")
            assert client.connect(1.0, background_review=True) is False
            assert client.background_review is False
            client.close()
            _close_bridge_client()
            assert _names(server_mod._build_server(background_review=True)) == []
            _close_bridge_client()
            assert tracker.leaked_dir_fds() == set()
            assert tracker.leaked_socks() == set()
    finally:
        _close_bridge_client()
        client.close()
        bound_sock.close()
        shutil.rmtree(home.parent, ignore_errors=True)


def _setup_missing_no_alt(sock_dir: Path, sock_path: Path, socks: list, _dirs: list):
    socks.append(_listen_raw(sock_dir / "bridge-99999.sock"))
    return str(sock_path), errno.ENOENT, "bridge.sock", 1


def _setup_sock_mode(_sock_dir: Path, sock_path: Path, socks: list, _dirs: list):
    socks.append(_listen_raw(sock_path, dir_mode=0o700, sock_mode=0o644))
    return str(sock_path), errno.EACCES, "Invalid socket entry", 1


def _setup_dir_mode(_sock_dir: Path, sock_path: Path, socks: list, _dirs: list):
    socks.append(_listen_raw(sock_path, dir_mode=0o755, sock_mode=0o600))
    return str(sock_path), errno.EACCES, "Invalid socket directory", 1


def _setup_regular_file(sock_dir: Path, sock_path: Path, _socks: list, _dirs: list):
    sock_dir.mkdir(parents=True, mode=0o700, exist_ok=True)
    os.chmod(sock_dir, 0o700)
    fd = os.open(os.fspath(sock_path), os.O_CREAT | os.O_WRONLY, 0o600)
    os.close(fd)
    os.chmod(sock_path, 0o600)
    return str(sock_path), errno.EACCES, "Invalid socket entry", 1


def _setup_sock_sym(sock_dir: Path, sock_path: Path, socks: list, dirs: list):
    real_dir = Path(tempfile.mkdtemp(prefix="hmr-sym-", dir="/tmp"))
    dirs.append(real_dir)
    real_sock = real_dir / "real.sock"
    socks.append(_listen_raw(real_sock))
    sock_dir.mkdir(parents=True, mode=0o700, exist_ok=True)
    os.chmod(sock_dir, 0o700)
    os.symlink(real_sock, sock_path)
    return str(sock_path), errno.EACCES, "Invalid socket entry", 1


def _setup_dir_sym(sock_dir: Path, sock_path: Path, socks: list, dirs: list):
    real_dir = Path(tempfile.mkdtemp(prefix="hmr-pdir-", dir="/tmp"))
    dirs.append(real_dir)
    socks.append(_listen_raw(real_dir / "bridge.sock"))
    sock_dir.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    os.symlink(real_dir, sock_dir)
    return str(sock_path), errno.ENOTDIR, "", 0


def _setup_slash(_sock_dir: Path, sock_path: Path, socks: list, _dirs: list):
    socks.append(_listen_raw(sock_path))
    return f"{sock_path}/", errno.EINVAL, "Invalid socket path", 0


def _setup_nul(_sock_dir: Path, sock_path: Path, _socks: list, _dirs: list):
    return f"{sock_path}\x00extra", errno.EINVAL, "Invalid socket path", 0


def _setup_dotdot(sock_dir: Path, _sock_path: Path, _socks: list, _dirs: list):
    return f"{sock_dir}/..", errno.EINVAL, "Invalid socket path", 0


_DENIAL_BUILDERS = {
    "missing_no_alt": _setup_missing_no_alt,
    "sock_mode": _setup_sock_mode,
    "dir_mode": _setup_dir_mode,
    "regular_file": _setup_regular_file,
    "sock_sym": _setup_sock_sym,
    "dir_sym": _setup_dir_sym,
    "slash": _setup_slash,
    "nul_byte": _setup_nul,
    "dotdot": _setup_dotdot,
}


@_LINUX_ONLY
@pytest.mark.parametrize("case", list(_DENIAL_BUILDERS))
def test_long_path_denial_cases_raise_intended_reason_without_fd_leak(
    review_env, monkeypatch, case,
):
    """Each invalid long-path condition fails with its intended errno, zero leaks, no fallback."""
    home = _long_home("f")
    sock_dir = home / "run" / "delegated-mcp"
    sock_path = sock_dir / "bridge.sock"
    extra_socks: list[socket.socket] = []
    extra_dirs: list[Path] = []
    client = uds.StdioBridgeClient()
    try:
        target, expected_errno, expected_msg, expected_opens = _DENIAL_BUILDERS[case](
            sock_dir, sock_path, extra_socks, extra_dirs,
        )
        with _track_client_fds(monkeypatch) as tracker:
            raw_sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            try:
                with pytest.raises(OSError) as exc_info:
                    uds._connect_unix_socket(raw_sock, target)
                assert exc_info.value.errno == expected_errno
                if expected_msg:
                    assert expected_msg in str(exc_info.value)
            finally:
                raw_sock.close()
            assert tracker.dir_open_count() == expected_opens
            assert tracker.leaked_dir_fds() == set()
            assert tracker.leaked_socks() == set()

        # Embedded NUL cannot be stored in os.environ on POSIX; direct check above covers it.
        if case != "nul_byte":
            monkeypatch.setenv(uds.SOCKET_ENV, target)
            monkeypatch.setenv(uds.BOOTSTRAP_ENV, "unused-secret")
            with _track_client_fds(monkeypatch) as tracker:
                assert client.connect(1.0, background_review=True) is False
                assert client.background_review is False
                client.close()
                _close_bridge_client()
                assert _names(server_mod._build_server(background_review=True)) == []
                _close_bridge_client()
                assert tracker.leaked_dir_fds() == set()
                assert tracker.leaked_socks() == set()
    finally:
        _close_bridge_client()
        client.close()
        for sock in extra_socks:
            sock.close()
        for directory in extra_dirs:
            shutil.rmtree(directory, ignore_errors=True)
        shutil.rmtree(home.parent, ignore_errors=True)


@_LINUX_ONLY
def test_stdio_client_short_path_and_non_linux_skip_dir_fd_alias(
    review_env, monkeypatch,
):
    """Short Linux paths and non-Linux platforms call sock.connect without O_DIRECTORY alias."""
    agent = _make_agent("sess-short-alias", is_review=True)
    home = _long_home("n")
    long_path = home / "run" / "delegated-mcp" / "bridge.sock"
    long_sock = _listen_raw(long_path)
    client = uds.StdioBridgeClient()
    try:
        fds_before = _open_socket_or_dir_fds()
        assert uds.acquire_listener() is True
        assert len(os.fsencode(str(uds.bridge_path()))) <= 107
        secret = uds.register_child(agent)

        with _review_lease_ctx(agent, cwd=review_env.proj):
            monkeypatch.setenv(uds.SOCKET_ENV, str(uds.bridge_path()))
            monkeypatch.setenv(uds.BOOTSTRAP_ENV, secret)
            with _track_client_fds(monkeypatch) as tracker:
                assert client.connect(2.0, background_review=True) is True
                assert tracker.dir_open_count() == 0
                assert tracker.leaked_dir_fds() == set()
                client.close()
                assert tracker.leaked_socks() == set()

        monkeypatch.setattr(sys, "platform", "darwin")
        monkeypatch.setenv(uds.SOCKET_ENV, str(long_path))
        with _track_client_fds(monkeypatch) as tracker:
            assert client.connect(1.0, background_review=True) is False
            assert tracker.dir_open_count() == 0
            assert tracker.leaked_dir_fds() == set()
            assert tracker.leaked_socks() == set()

        uds.unregister_child(agent)
        _release_all_listeners()
        assert _open_socket_or_dir_fds() == fds_before
    finally:
        client.close()
        uds.unregister_child(agent)
        _release_all_listeners()
        long_sock.close()
        shutil.rmtree(home.parent, ignore_errors=True)
