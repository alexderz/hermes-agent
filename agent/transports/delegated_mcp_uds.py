# health: allow FILE_LINES -- delegated browser/CUA bridge keeps UDS framing and cancellation teardown together
"""Parent Unix-socket bridge for stdio session tools.

Fail-closed rules: the peer uid must equal ``os.geteuid()``, each child presents
its own bootstrap secret, session calls are checked with ``host_id="stdio"``,
and the lease token is never placed in environ. Platforms without peer
credentials do not listen. This front has no TCP listener and no loopback
substitute.
"""

from __future__ import annotations

import atexit
import contextlib
import contextvars
import errno
import hmac
import json
import logging
import math
import os
import queue
import secrets
import select
import socket
import stat
import struct
import sys
import threading
import time
import weakref
from pathlib import Path
from typing import Any

try:  # POSIX: serializes bind/claim/sweep against other Hermes processes
    import fcntl
except ImportError:  # pragma: no cover - Windows has no fcntl
    fcntl = None  # type: ignore[assignment]

SOCKET_ENV = "HERMES_DELEGATED_MCP_SOCKET"
BOOTSTRAP_ENV = "HERMES_DELEGATED_MCP_BOOTSTRAP"
DEFAULT_CALL_TIMEOUT_S = 60.0
SECRET_CAPTURE_TIMEOUT_S = 600.0
SECRET_CAPTURE_CLIENT_TIMEOUT_S = 610.0
BROWSER_EXEC_TIMEOUT_S = 300.0
APPROVAL_WAIT_FALLBACK_S = 360.0
REMOTE_EXEC_MAX_TIMEOUT_S = 300.0
REMOTE_PROCESS_GRACE_S = 60.0
REMOTE_MACHINES_TIMEOUT_S = 120.0
CLIENT_MAX_FRAME_BYTES = 512 * 1024
REMOTE_EXECUTOR_WORKERS = 4
REMOTE_EXECUTOR_QUEUE_CAP = 4
WEB_EXECUTOR_WORKERS = 4
WEB_EXECUTOR_QUEUE_CAP = 4
WEB_CUA_TIMEOUT_NAMES = (
    "browser_exec",
    "browser_vault",
    "browser_cdp",
    "browser_dialog",
    "computer_use",
)

from tools.user_device.remote_nodes import REMOTE_NODE_MCP_TOOLS, REMOTE_NODE_TOOL_ORDER


def _max_safe_timeout_s() -> float:
    try:
        from agent.deadline import MAX_SAFE_TIMEOUT_S
        return float(MAX_SAFE_TIMEOUT_S)
    except Exception:  # health: allow BLE001 -- only narrows a deadline when the cap is unreadable
        return 1_000_000.0


def _approval_wait_budget_s() -> float:
    """Approvals.timeout plus the human-wait margin, so an approval card is never cut short."""
    try:
        from approval.human_wait import human_wait_ceiling
        budget = float(human_wait_ceiling())
        if not math.isfinite(budget):
            budget = APPROVAL_WAIT_FALLBACK_S
    except Exception:  # health: allow BLE001 -- fall back to the default approvals.timeout + margin
        budget = APPROVAL_WAIT_FALLBACK_S
    return min(_max_safe_timeout_s(), max(DEFAULT_CALL_TIMEOUT_S, budget))


def _call_timeout_s(tool_name: Any) -> float:
    if tool_name == "secret_capture":
        return SECRET_CAPTURE_TIMEOUT_S
    if tool_name == "browser_exec":
        return BROWSER_EXEC_TIMEOUT_S
    if tool_name in {"browser_vault", "browser_cdp", "browser_dialog", "computer_use"}:
        return _approval_wait_budget_s()
    if tool_name == "cronjob_manage":
        return _approval_wait_budget_s()
    if tool_name in REMOTE_NODE_MCP_TOOLS:
        if tool_name == "remote_machines":
            return min(_max_safe_timeout_s(), max(REMOTE_MACHINES_TIMEOUT_S, _approval_wait_budget_s()))
        grace = REMOTE_EXEC_MAX_TIMEOUT_S if tool_name == "remote_exec" else REMOTE_PROCESS_GRACE_S
        return min(_max_safe_timeout_s(), _approval_wait_budget_s() + grace)
    return DEFAULT_CALL_TIMEOUT_S


def _tool_timeouts_from_hello(frame: dict) -> dict[str, float]:
    raw = frame.get("tool_timeouts") if isinstance(frame, dict) else None
    if not isinstance(raw, dict):
        return {}
    limit = _max_safe_timeout_s()
    out: dict[str, float] = {}
    for name, value in raw.items():
        if (
            isinstance(name, str)
            and isinstance(value, (int, float))
            and not isinstance(value, bool)
            and math.isfinite(value)
            and value > 0
        ):
            out[name] = min(limit, float(value))
    return out
MAX_FRAME_BYTES = 1 << 20
WRITER_QUEUE_MAX = 16
# Bound on the client's diagnostic frame history. The client lives as long as
# the MCP child process, so keeping every frame would grow without limit.
CLIENT_FRAME_HISTORY_MAX = 128
LIST_CONNECT_BUDGET_S = 1.0
HOST_ID = "stdio"
_BOOTSTRAP_MAX_LEN = 128
_CANCEL_ATTR = "_delegated_mcp_cancel"
logger = logging.getLogger(__name__)

_SOCK_NAME = "bridge.sock"
_LOCK_NAME = ".bridge.lock"
_LINUX_UNIX_PATH_MAX_BYTES = 107  # sockaddr_un.sun_path (108 bytes) minus trailing NUL.
_DUMMY_BOOTSTRAP = secrets.token_urlsafe(32)

_state = threading.Lock()
_conn_lock = threading.Lock()
_worker_lock = threading.Lock()
_refs = 0
_runtime: _Runtime | None = None
_conns: list[_Conn] = []
_children: list[tuple[str, weakref.ref, Any, str | None]] = []
_workers: dict[int, _Worker] = {}
_atexit_registered = False
_stdio_client_for_tests: StdioBridgeClient | None = None
_secret_slot_lock = threading.Lock()
_secret_slots: dict[tuple[str, str], dict] = {}
_active_call_lock = threading.Lock()
_active_calls: dict[int, list[dict]] = {}
_lease_calls: dict[str, list[dict]] = {}


class _Runtime:
    def __init__(self, sock: socket.socket, path: Path, inode: int | None = None) -> None:
        self.sock = sock
        self.path = path
        # Inode this process bound. Shutdown unlinks only this one: a successor
        # may already own the name (it reclaims a closed socket as stale).
        self.inode = inode
        self.stop = threading.Event()
        self.thread = threading.Thread(
            target=_demux, args=(self,), name="delegated-mcp-bridge", daemon=True,
        )


class _Conn:
    def __init__(self, sock: socket.socket) -> None:
        self.sock = sock
        self.buf = bytearray()
        self.outbox: queue.Queue[bytes] = queue.Queue(maxsize=WRITER_QUEUE_MAX)
        self._agent: weakref.ref | None = None
        self.profile_home: str | None = None
        self.background_review = False
        self.background_review_authorized = False
        self.unregistered = False
        self.ready = False
        self.closed = False
        self.rejected = False
        self.pending: bytes | None = None

    def agent(self) -> Any:
        ref = self._agent
        return None if ref is None else ref()

    def bind(self, agent: Any, *, profile_home: str | None = None) -> None:
        self._agent = _agent_ref(agent)
        self.profile_home = profile_home
        self.ready = True


class _Worker:
    def __init__(self, agent: Any) -> None:
        self.agent = agent
        self.queue: queue.Queue[Any] = queue.Queue(maxsize=1)
        self.stop = threading.Event()
        self.thread = threading.Thread(
            target=_worker_main, args=(self,), name="delegated-mcp-worker", daemon=True,
        )


_BOUND_NAME: str | None = None


def bridge_path() -> Path:
    """``<HERMES_HOME>/run/delegated-mcp/<name>.sock`` for the socket this process bound.

    The name is per process: ``bridge.sock`` when it is free or stale, otherwise
    ``bridge-<pid>.sock`` (plus a random suffix if that is taken too). Several
    Hermes processes share one HERMES_HOME — the long-lived server process,
    standalone workers, one-shot runs — and a single fixed name let the newest
    process unlink a live listener, orphaning it on an unlinked inode so every
    child that connected afterwards got no session tools (``delegate_task``,
    ``intercom``, ``session_role``).
    """
    runtime = _runtime
    if runtime is not None:
        return runtime.path
    from hermes_constants import get_process_hermes_home

    return Path(get_process_hermes_home()) / "run" / "delegated-mcp" / (_BOUND_NAME or _SOCK_NAME)


def peer_credentials_supported() -> bool:
    """True when this platform can read a Unix-socket peer uid."""
    if hasattr(socket, "SO_PEERCRED"):
        return True
    return callable(getattr(socket, "getpeereid", None))


def _peer_uid(conn: socket.socket) -> int | None:
    """Peer uid from ``SO_PEERCRED`` (uid is the second int) or ``getpeereid``."""
    if hasattr(socket, "SO_PEERCRED"):
        try:
            raw = conn.getsockopt(
                socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"),
            )
            _pid, uid, _gid = struct.unpack("3i", raw)
            return int(uid)
        except (OSError, struct.error):
            return None
    getpeereid = getattr(socket, "getpeereid", None)
    if not callable(getpeereid):
        return None
    try:
        return int(getpeereid(conn)[0])
    except OSError:
        return None


def _mkdir_0700(path: Path) -> None:
    previous = os.umask(0)
    try:
        os.mkdir(path, 0o700)
    finally:
        os.umask(previous)


def _ensure_dir(path: Path, *, require_mode: bool) -> bool:
    """Create ``path`` at 0700 only when ``lstat`` says it is absent. Never chmod."""
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        try:
            _mkdir_0700(path)
        except FileExistsError:
            pass
        except OSError:
            return False
        try:
            st = os.lstat(path)
        except OSError:
            return False
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
        return False
    if st.st_uid != os.geteuid():
        return False
    if require_mode and stat.S_IMODE(st.st_mode) != 0o700:
        return False
    return True


def _socket_owned(st: os.stat_result) -> bool:
    return stat.S_ISSOCK(st.st_mode) and st.st_uid == os.geteuid()


def _socket_mode_ok(st: os.stat_result) -> bool:
    return _socket_owned(st) and stat.S_IMODE(st.st_mode) == 0o600


def _socket_is_live(dir_fd: int, name: str) -> bool:
    """True when something is accepting on ``name``.

    A refused connection proves the socket is stale. Any other failure counts as
    live: an unknown state must never cost another process its listener, which is
    exactly how a second Hermes process used to orphan a live one.
    """
    probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        probe.settimeout(0.2)
        probe.connect(f"/proc/self/fd/{dir_fd}/{name}")
        return True
    except (ConnectionRefusedError, FileNotFoundError):
        return False
    except OSError:
        return True
    finally:
        try:
            probe.close()
        except OSError:
            pass


def _clear_stale_socket(dir_fd: int, name: str = _SOCK_NAME) -> bool:
    """Unlink a stale socket only when ``lstat`` proves ours and nothing is listening."""
    try:
        st = os.lstat(name, dir_fd=dir_fd)
    except FileNotFoundError:
        return True
    except OSError:
        return False
    if not _socket_owned(st):
        return False
    if _socket_is_live(dir_fd, name):
        return False
    try:
        os.unlink(name, dir_fd=dir_fd)
    except FileNotFoundError:
        return True  # a peer removed the name first: it is free either way
    except OSError:
        return False
    return True


def _fchmod_socket(dir_fd: int, sock: socket.socket, name: str) -> None:
    # Linux open() of a socket pathname returns ENXIO. fchmod the bound fd,
    # which is the same inode the directory-fd bind created.
    try:
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=dir_fd)
    except OSError:
        os.fchmod(sock.fileno(), 0o600)
        return
    try:
        os.fchmod(fd, 0o600)
    finally:
        os.close(fd)


def _unlink_owned_name(dir_fd: int, name: str) -> None:
    try:
        st = os.lstat(name, dir_fd=dir_fd)
    except OSError:
        return
    if _socket_owned(st):
        try:
            os.unlink(name, dir_fd=dir_fd)
        except OSError:
            pass


def _create_socket(dir_fd: int, name: str, path: Path) -> tuple[_Runtime | None, str]:
    """Bind and listen on ``name``. ``("busy")`` when the name is taken by a peer.

    A name this call did not bind is never unlinked: the loser of a bind race
    must not delete the winner's socket, which is the only thing that made the
    old single-name design lose the listener outright.
    """
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    bound = False
    handed_off = False
    try:
        previous = os.umask(0o177)
        try:
            sock.bind(f"/proc/self/fd/{dir_fd}/{name}")
            bound = True
        except OSError as exc:
            return None, "busy" if exc.errno == errno.EADDRINUSE else "error"
        finally:
            os.umask(previous)
        _fchmod_socket(dir_fd, sock, name)
        st = os.lstat(name, dir_fd=dir_fd)
        if not _socket_mode_ok(st):
            _unlink_owned_name(dir_fd, name)  # ours: this call bound it
            return None, "error"
        sock.listen(16)
        sock.setblocking(False)
        handed_off = True
        return _Runtime(sock, path, st.st_ino), "ok"
    except OSError:
        if bound:
            _unlink_owned_name(dir_fd, name)
        return None, "error"
    finally:
        if not handed_off:
            try:
                sock.close()
            except OSError:
                pass


def _candidate_names() -> tuple[str, ...]:
    """Socket names to try, most conventional first. Never the same name twice."""
    names = [
        _SOCK_NAME,
        f"bridge-{os.getpid()}.sock",
        f"bridge-{os.getpid()}-{secrets.token_hex(4)}.sock",
    ]
    return tuple(dict.fromkeys(names))


def _claim_name(dir_fd: int, name: str, *, may_unlink: bool = True) -> str:
    """``"ok"`` (bindable here), ``"busy"`` (a live peer serves it), or ``"refuse"``.

    ``refuse`` means the entry at ``name`` is not a socket we own — a symlink, a
    plain file, or another uid's socket. That fails the whole bind closed, the
    same as before this change: a hostile entry at the canonical path is a
    misconfiguration, not a second Hermes process. ``busy`` is the normal
    multi-process case (a long-lived server, a standalone worker, a one-shot run all
    share one HERMES_HOME) and falls back to a per-process name.

    ``may_unlink`` is False when the bind lock could not be taken. Reclaiming a
    name then would be a blind unlink with no serialization, so an existing
    socket reads as busy and this process takes its own name instead.
    """
    try:
        st = os.lstat(name, dir_fd=dir_fd)
    except FileNotFoundError:
        return "ok"
    except OSError:
        return "refuse"
    if not _socket_owned(st):
        return "refuse"
    if _socket_is_live(dir_fd, name):
        return "busy"
    if not may_unlink:
        return "busy"
    return "ok" if _clear_stale_socket(dir_fd, name) else "refuse"


def _sweep_dead_sockets(dir_fd: int, *, keep: str) -> None:
    """Best-effort removal of our own bridge sockets with no listener behind them.

    Runs under ``_bind_lock``, so a cooperating process cannot be sitting between
    ``bind()`` and ``listen()`` while this looks: a refused connection here means
    the owner is gone, not mid-bind.
    """
    try:
        names = os.listdir(dir_fd)
    except OSError:
        return
    for name in names:
        if name == keep or not name.endswith(".sock"):
            continue
        if name != _SOCK_NAME and not name.startswith("bridge-"):
            continue
        try:
            st = os.lstat(name, dir_fd=dir_fd)
        except OSError:
            continue
        if not _socket_owned(st) or _socket_is_live(dir_fd, name):
            continue
        try:
            os.unlink(name, dir_fd=dir_fd)
        except OSError:
            pass


@contextlib.contextmanager
def _bind_lock(dir_fd: int):
    """Serialize claim/unlink/bind/listen/sweep across Hermes processes.

    Yields ``True`` when the lock is actually held. Without it, two processes can
    interleave while the winner sits between ``bind()`` and ``listen()``: the
    loser sees a refused connection, calls the socket stale and unlinks the
    winner, and neither ends up serving.
    """
    flags = os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)
    fd = -1
    locked = False
    try:
        fd = os.open(_LOCK_NAME, flags, 0o600, dir_fd=dir_fd)
    except OSError:
        fd = -1
    if fd >= 0 and fcntl is not None:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            locked = True
        except OSError:
            locked = False
    try:
        yield locked
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass


def _bind_listener() -> _Runtime | None:
    global _BOUND_NAME
    path = bridge_path()
    if not _ensure_dir(path.parent.parent, require_mode=False):
        return None
    if not _ensure_dir(path.parent, require_mode=True):
        return None
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    cloexec = getattr(os, "O_CLOEXEC", 0)
    if cloexec:
        flags |= cloexec
    if not (flags & os.O_NOFOLLOW) or not (flags & os.O_DIRECTORY):
        return None
    try:
        dir_fd = os.open(os.fspath(path.parent), flags)
    except OSError:
        return None
    try:
        try:
            st = os.fstat(dir_fd)
        except OSError:
            return None
        if (
            not stat.S_ISDIR(st.st_mode)
            or st.st_uid != os.geteuid()
            or stat.S_IMODE(st.st_mode) != 0o700
        ):
            return None
        with _bind_lock(dir_fd) as locked:
            for name in _candidate_names():
                verdict = _claim_name(dir_fd, name, may_unlink=locked)
                if verdict == "busy":
                    continue  # another live process serves this name: take our own
                if verdict != "ok":
                    if name == _SOCK_NAME:
                        return None  # hostile or unreadable entry on the canonical path
                    continue
                runtime, reason = _create_socket(dir_fd, name, path.parent / name)
                if runtime is None:
                    if name == _SOCK_NAME and reason != "busy":
                        return None  # claimed it and still could not bind: fail closed
                    continue
                _BOUND_NAME = name
                if locked:
                    _sweep_dead_sockets(dir_fd, keep=name)
                return runtime
            return None
    finally:
        os.close(dir_fd)


def _unlink_if_own_inode(path: Path, inode: int | None) -> None:
    """Unlink ``path`` only when it is still the socket inode this process bound.

    Shutdown closes the listener before it unlinks, and a closed socket still
    looks stale to a peer: the name can already belong to a successor. Removing
    that successor's inode is the same orphaned-listener failure as the shared
    name, just on restart instead of startup.
    """
    parent = path.parent
    try:
        dir_fd = os.open(
            os.fspath(parent),
            os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
            | getattr(os, "O_CLOEXEC", 0),
        )
    except OSError:
        return
    try:
        with _bind_lock(dir_fd) as locked:
            if not locked:
                return  # cannot serialize: never unlink on a guess
            try:
                st = os.lstat(path.name, dir_fd=dir_fd)
            except OSError:
                return
            if not _socket_owned(st):
                return
            if inode is not None and st.st_ino != inode:
                return  # a successor owns the name now: leave it alone
            try:
                os.unlink(path.name, dir_fd=dir_fd)
            except OSError:
                pass
    finally:
        os.close(dir_fd)


def _stop_workers() -> None:
    with _worker_lock:
        workers = list(_workers.values())
        _workers.clear()
    for worker in workers:
        worker.stop.set()
        try:
            worker.queue.put_nowait(None)
        except queue.Full:
            pass


def _shutdown_runtime(runtime: _Runtime) -> None:
    runtime.stop.set()
    try:
        runtime.sock.close()
    except OSError:
        pass
    thread = runtime.thread
    if thread.is_alive() and threading.current_thread() is not thread:
        thread.join(timeout=3)
    _stop_workers()
    with _conn_lock:
        conns = list(_conns)
        _conns.clear()
    for conn in conns:
        conn.closed = True
        try:
            conn.sock.close()
        except OSError:
            pass
    _unlink_if_own_inode(runtime.path, runtime.inode)


def _atexit_release() -> None:
    global _refs
    with _state:
        _refs = min(_refs, 1)
    release_listener()


def acquire_listener() -> bool:
    """Listen on the bridge socket. False leaves session tools unregistered."""
    global _refs, _runtime, _atexit_registered
    if not peer_credentials_supported():
        return False
    with _state:
        if _refs > 0 and _runtime is not None:
            _refs += 1
            return True
        runtime = _bind_listener()
        if runtime is None:
            return False
        _runtime = runtime
        _refs += 1
        if not _atexit_registered:
            atexit.register(_atexit_release)
            _atexit_registered = True
        runtime.thread.start()
        return True


def release_listener() -> None:
    """Drop one listener ref. The last ref unlinks a socket we still own."""
    global _refs, _runtime
    with _state:
        if _refs <= 0 or _runtime is None:
            _refs = 0
            return
        _refs -= 1
        if _refs > 0:
            return
        runtime = _runtime
        _runtime = None
    _shutdown_runtime(runtime)


def _agent_ref(agent: Any) -> Any:
    """Weakref when the object allows it. Otherwise a strong thunk."""
    try:
        return weakref.ref(agent)
    except TypeError:
        return lambda: agent


def _current_override_home() -> str | None:
    try:
        from hermes_constants import get_hermes_home_override
        return get_hermes_home_override()
    except (ImportError, RuntimeError, OSError):
        return None


def _agent_profile_home(agent: Any, registered_home: str | None = None) -> str | None:
    if registered_home:
        return registered_home
    try:
        from agent.system_prompt import _agent_home
        home = _agent_home(agent)
        if home is not None:
            return str(home)
    except (ImportError, AttributeError, RuntimeError, OSError):
        logger.debug("delegated agent profile home probe failed", exc_info=True)
    return None


def register_child(agent: Any) -> str:
    """Mint a 256-bit bootstrap secret bound to ``agent``. Not written to environ."""
    secret = secrets.token_urlsafe(32)
    profile_home = _current_override_home()
    with _state:
        # The registry holds the agent until unregister. The connection itself
        # keeps only a weakref, so a dropped peer does not extend that lifetime.
        _children.append((secret, _agent_ref(agent), agent, profile_home))
    return secret


def _is_child_registered(agent: Any) -> bool:
    with _state:
        return any(row[2] is agent for row in _children)


def unregister_child(agent: Any) -> None:
    stale: Any = None
    # Strict lock order: _state -> _worker_lock (matches _enqueue_worker_item and _ensure_worker).
    # Keep only O(1) non-blocking memory operations under these locks.
    with _state:
        _children[:] = [row for row in _children if row[2] is not agent]
        with _worker_lock:
            worker = _workers.get(id(agent))
            if worker is not None and worker.agent is agent:
                _workers.pop(id(agent), None)
                worker.stop.set()
                try:
                    stale = worker.queue.get_nowait()
                except queue.Empty:
                    stale = None
                try:
                    worker.queue.put_nowait(None)
                except queue.Full:
                    pass
            else:
                worker = None
    if isinstance(stale, dict):
        _abort_locked(stale)
        stale_conn = stale.get("conn")
        if stale_conn is not None:
            _error(stale_conn, stale.get("id"), "lease_revoked")
    with _conn_lock:
        conns = [conn for conn in _conns if conn.agent() is agent]
    for conn in conns:
        conn.unregistered = True
        _abort_conn_calls(conn)


def _bootstrap_comparable(presented: Any) -> bool:
    # hmac.compare_digest rejects a non-ASCII str. Same cap as the lease scan.
    return (
        isinstance(presented, str)
        and len(presented) <= _BOOTSTRAP_MAX_LEN
        and presented.isascii()
    )


def _digest(left: str, right: str) -> bool:
    """One compare. A TypeError is a miss so the rest of the scan still runs."""
    try:
        return bool(hmac.compare_digest(left, right))
    except TypeError:
        return False


def _match_bootstrap_child(presented: Any) -> tuple[Any, str | None]:
    """Scan every registered secret, then one dummy. Returns ``(agent, profile_home)`` atomically."""
    with _state:
        snapshot = list(_children)
    valid = _bootstrap_comparable(presented)
    hits: list[tuple[weakref.ref, str | None]] = []
    for row in snapshot:
        secret, ref = row[0], row[1]
        profile_home = row[3] if len(row) >= 4 else None
        if valid and isinstance(presented, str):
            if _digest(presented, secret):
                hits.append((ref, profile_home))
        else:
            _digest(_DUMMY_BOOTSTRAP, secret)
    _digest(_DUMMY_BOOTSTRAP, _DUMMY_BOOTSTRAP)
    if not valid or len(hits) != 1:
        return None, None
    ref, profile_home = hits[0]
    agent = ref()
    if agent is None:
        return None, None
    return agent, profile_home


def _match_bootstrap(presented: Any) -> Any:
    """Scan every registered secret, then one dummy. No early exit on a hit."""
    return _match_bootstrap_child(presented)[0]


def _transmit(sock: socket.socket, data: bytes) -> int | None:
    """One non-blocking send. A patched sender may return None once it accepts ``data``."""
    return sock.send(data)


def _apply_send(conn: _Conn, data: bytes) -> bool:
    """Write ``data`` without blocking. False parks the unsent tail on this connection."""
    try:
        sent = _transmit(conn.sock, data)
    except BlockingIOError:
        conn.pending = data
        return False
    except OSError:
        _drop(conn)
        return False
    if sent is None or sent >= len(data):
        conn.pending = None
        return True
    sent = max(sent, 0)
    conn.pending = data[sent:]
    return False


def _write_direct(conn: _Conn, payload: dict) -> None:
    if conn.closed:
        return
    data = (json.dumps(payload) + "\n").encode()
    if conn.pending:
        try:
            conn.outbox.put_nowait(data)
        except queue.Full:
            return
        return
    _apply_send(conn, data)


def _enqueue_out(conn: _Conn, payload: dict) -> None:
    if conn.closed:
        return
    data = (json.dumps(payload) + "\n").encode()
    try:
        conn.outbox.put_nowait(data)
    except queue.Full:
        return


def _error(conn: _Conn, call_id: Any, code: str, *, direct: bool = False) -> None:
    payload = {"type": "error", "id": call_id, "code": code, "message": code}
    if direct:
        _write_direct(conn, payload)
    else:
        _enqueue_out(conn, payload)


def _result(conn: _Conn, call_id: Any, *, ok: bool, text: str) -> None:
    _enqueue_out(conn, {"type": "tool_result", "id": call_id, "ok": ok, "text": text})


def _drop(conn: _Conn) -> None:
    if conn.closed:
        return
    _abort_conn_calls(conn)
    conn.closed = True
    try:
        conn.sock.shutdown(socket.SHUT_WR)
    except OSError:
        pass
    try:
        conn.sock.close()
    except OSError:
        pass
    with _conn_lock:
        if conn in _conns:
            _conns.remove(conn)


def _inline_secret_capture_for_agent(agent: Any, profile_home: str | None) -> bool:
    from agent.transports.delegated_mcp_tools import is_inline_secret_capture_enabled

    home = _agent_profile_home(agent, profile_home)
    lease = getattr(agent, "_delegated_mcp_lease", None)
    lease_ctx = getattr(lease, "context", None) if lease is not None else None
    if isinstance(lease_ctx, contextvars.Context):
        def _read() -> bool:
            if home:
                from hermes_constants import get_hermes_home_override
                if get_hermes_home_override() is None:
                    from tools.clarify_secret import profile_secret_scope
                    with profile_secret_scope(home):
                        return is_inline_secret_capture_enabled() is True
            return is_inline_secret_capture_enabled() is True

        return lease_ctx.copy().run(_read)
    if home:
        from tools.clarify_secret import profile_secret_scope
        with profile_secret_scope(home):
            return is_inline_secret_capture_enabled() is True
    return is_inline_secret_capture_enabled() is True


def _expected_home_key_for_conn(conn: _Conn, agent: Any) -> str | None:
    home = _agent_profile_home(agent, conn.profile_home)
    if not home:
        return None
    try:
        from hermes_constants import hermes_home_key
        return hermes_home_key(home)
    except (RuntimeError, OSError) as exc:
        logger.debug("delegated profile home key resolution failed", exc_info=True)
        from agent.delegated_mcp_scope import DelegatedMcpLeaseError
        raise DelegatedMcpLeaseError("lease rejected") from exc


def _call_timeout_for_agent(agent: Any, profile_home: str | None, tool_name: Any) -> float:
    """Resolve a tool budget inside the agent's own profile (satellite approvals.timeout differ)."""
    profile_budget_tools = (
        {"cronjob_manage", "browser_vault", "browser_cdp", "browser_dialog", "computer_use"}
        | REMOTE_NODE_MCP_TOOLS
    )
    if tool_name not in profile_budget_tools:
        return _call_timeout_s(tool_name)
    home = _agent_profile_home(agent, profile_home)
    if home:
        try:
            from hermes_constants import get_hermes_home_override
            if get_hermes_home_override() is None:
                from tools.clarify_secret import profile_secret_scope
                with profile_secret_scope(home):
                    return _call_timeout_s(tool_name)
        except Exception:  # health: allow BLE001 -- budget lookup must not block hello or call setup
            logger.debug("delegated approval budget profile scope failed", exc_info=True)
    return _call_timeout_s(tool_name)


def _agent_is_operator_session(agent: Any) -> bool:
    """False for subagent/fork/delegated-child sessions, which never inherit the profile policy."""
    try:
        from agent.delegation_context import is_delegated_child_context
        if is_delegated_child_context():
            return False
    except Exception:  # health: allow BLE001 -- a failed probe fails closed to subagent
        return False
    if getattr(agent, "_remote_caller_kind", None) in ("subagent", "fork"):
        return False
    if str(getattr(agent, "platform", "") or "") == "subagent":
        return False
    return not getattr(agent, "_branched_from", None)


def _profile_remote_nodes_enabled(home: str) -> bool:
    """Live profile policy check for an operator session at hello/reconnect time."""
    from pathlib import Path  # health: allow PLC0415 -- lazy import keeps this module import-light

    from tools.user_device.remote_policy import resolve_profile_policy  # health: allow PLC0415 -- lazy import

    access = resolve_profile_policy(profile_home=Path(home))
    return bool(access.enabled and access.allowed_machines)


def _remote_nodes_enabled_for_agent(agent: Any, profile_home: str | None) -> bool:
    """UX hint only: True when this agent's lease scope currently allows remote machines."""
    try:
        from tools.user_device.remote_policy import effective_access

        def _check() -> bool:
            access = effective_access()
            return bool(access.enabled and access.allowed_machines)

        lease = getattr(agent, "_delegated_mcp_lease", None)
        ctx = getattr(lease, "context", None) if lease is not None else None
        if isinstance(ctx, contextvars.Context):
            return bool(ctx.copy().run(_check))
        home = _agent_profile_home(agent, profile_home)
        if home:
            from tools.clarify_secret import profile_secret_scope
            with profile_secret_scope(home):
                if _agent_is_operator_session(agent):
                    return bool(_profile_remote_nodes_enabled(home))
                return bool(_check())
        return bool(_check())
    except Exception:  # health: allow BLE001 -- a probe failure keeps remote tools unregistered
        logger.debug("delegated remote_nodes_enabled probe failed", exc_info=True)
        return False


def _in_agent_scope(agent: Any, profile_home: str | None, read: Any) -> Any:
    """Run a probe inside the agent's profile and lease context; ``None`` on failure."""
    home = _agent_profile_home(agent, profile_home)
    lease = getattr(agent, "_delegated_mcp_lease", None)
    ctx = getattr(lease, "context", None) if lease is not None else None

    def _inner() -> Any:
        if home:
            try:
                from hermes_constants import get_hermes_home_override
                if get_hermes_home_override() is None:
                    from tools.clarify_secret import profile_secret_scope
                    with profile_secret_scope(home):
                        return read(home)
            except Exception:  # health: allow BLE001 -- a scope probe failure stays closed
                logger.debug("delegated profile-scope probe failed", exc_info=True)
                return None
        try:
            return read(home)
        except Exception:  # health: allow BLE001 -- a probe failure stays closed
            logger.debug("delegated profile-scope probe failed", exc_info=True)
            return None

    if isinstance(ctx, contextvars.Context):
        return ctx.copy().run(_inner)
    return _inner()


def _read_in_agent_scope(agent: Any, profile_home: str | None, read: Any) -> bool:
    """Run a boolean probe inside the agent's profile and lease context, failing closed."""
    return _in_agent_scope(agent, profile_home, read) is True


def _browser_tools_for_agent(agent: Any, profile_home: str | None) -> tuple[str, ...]:
    """hello hint: exact ordered browser tools enabled, selected and available for this agent."""
    try:
        from agent.transports import delegated_mcp_tools as dmt

        result = _in_agent_scope(
            agent, profile_home,
            lambda home: dmt.available_browser_tools_for_agent(agent, profile_home=home),
        )
        if not isinstance(result, (tuple, list)):
            return ()
        allowed = set(dmt.WEB_CUA_MCP_TOOL_ORDER)
        chosen = {name for name in result if isinstance(name, str) and name in allowed}
        return tuple(name for name in dmt.WEB_CUA_MCP_TOOL_ORDER if name in chosen)
    except Exception:  # health: allow BLE001 -- hello hint fails closed
        logger.debug("delegated browser_tools hello probe failed", exc_info=True)
        return ()


def _computer_use_enabled_for_agent(agent: Any, profile_home: str | None) -> bool:
    """hello hint: computer_use opt-in, toolset selected, and the backend is available."""
    try:
        from agent.transports import delegated_mcp_tools as dmt

        def _read(home: Any) -> bool:
            if dmt.is_computer_use_enabled(profile_home=home) is not True:
                return False
            if not dmt._agent_tool_selected(agent, "computer_use", {"computer_use"}):
                return False
            return dmt._tool_backend_available("computer_use") is True

        return _read_in_agent_scope(agent, profile_home, _read)
    except Exception:  # health: allow BLE001 -- hello hint fails closed
        logger.debug("delegated computer_use hello probe failed", exc_info=True)
        return False


def _hello(conn: _Conn, frame: dict) -> None:
    agent, profile_home = _match_bootstrap_child(frame.get("bootstrap"))
    if agent is None:
        _error(conn, None, "bootstrap_rejected", direct=True)
        _drop(conn)
        return
    conn.bind(agent, profile_home=profile_home)
    requested_review = "background_review" in frame and frame.get("background_review") not in (False, None)
    lease = getattr(agent, "_delegated_mcp_lease", None)
    from agent.transports.background_review_mcp import (
        background_review_hello_payload,
        is_background_review_context,
    )

    if requested_review or is_background_review_context(agent, lease):
        conn.background_review = True

        def _build_review_hello(_home: Any) -> tuple[dict[str, Any], bool]:
            expected_home_key = None
            home_key_error = False
            try:
                expected_home_key = _expected_home_key_for_conn(conn, agent)
            except Exception:  # health: allow BLE001 -- home key failure stays closed on review hello
                home_key_error = True
            return background_review_hello_payload(
                agent,
                lease,
                expected_home_key=expected_home_key,
                home_key_error=home_key_error,
                server_id=secrets.token_hex(8),
                call_timeout_s=DEFAULT_CALL_TIMEOUT_S,
            )

        scoped = _in_agent_scope(agent, profile_home, _build_review_hello)
        if not isinstance(scoped, tuple) or len(scoped) != 2:
            body, authorized = background_review_hello_payload(
                agent,
                None,
                expected_home_key=None,
                home_key_error=True,
                server_id=secrets.token_hex(8),
                call_timeout_s=DEFAULT_CALL_TIMEOUT_S,
            )
        else:
            body, authorized = scoped
        conn.background_review_authorized = bool(authorized)
        if conn.background_review_authorized and _ensure_worker(agent, require_registered=True) is None:
            conn.background_review_authorized = False
            body, _ = background_review_hello_payload(
                agent,
                None,
                expected_home_key=None,
                home_key_error=True,
                server_id=secrets.token_hex(8),
                call_timeout_s=DEFAULT_CALL_TIMEOUT_S,
            )
        _write_direct(conn, body)
        return
    if _ensure_worker(agent, require_registered=True) is None:
        _error(conn, None, "bootstrap_rejected", direct=True)
        _drop(conn)
        return
    body: dict[str, Any] = {"type": "hello_ok", "server_id": secrets.token_hex(8)}
    try:
        enabled = _inline_secret_capture_for_agent(agent, profile_home)
    except Exception:  # health: allow BLE001 -- a config read must not block hello; default stays closed
        logger.debug("inline secret capture flag read failed", exc_info=True)
        enabled = False
    body["inline_secret_capture"] = enabled is True
    body["remote_nodes_enabled"] = _remote_nodes_enabled_for_agent(agent, profile_home) is True
    browser_tools = _browser_tools_for_agent(agent, profile_home)
    from agent.transports.delegated_mcp_tools import BROWSER_BASE_MCP_TOOLS, BROWSER_CDP_MCP_TOOLS

    body["browser_tools"] = list(browser_tools)
    body["browser_tools_enabled"] = bool(set(browser_tools) & BROWSER_BASE_MCP_TOOLS)
    body["browser_cdp_enabled"] = bool(set(browser_tools) & BROWSER_CDP_MCP_TOOLS)
    body["computer_use_enabled"] = _computer_use_enabled_for_agent(agent, profile_home) is True
    body["tool_timeouts"] = {
        "cronjob_manage": _call_timeout_for_agent(agent, profile_home, "cronjob_manage"),
        **{
            name: _call_timeout_for_agent(agent, profile_home, name)
            for name in REMOTE_NODE_TOOL_ORDER
        },
        **{
            name: _call_timeout_for_agent(agent, profile_home, name)
            for name in WEB_CUA_TIMEOUT_NAMES
        },
    }
    lease = getattr(agent, "_delegated_mcp_lease", None)
    token = getattr(lease, "token", None) if lease is not None else None
    if isinstance(token, str) and token:
        body["lease"] = token
    _write_direct(conn, body)


def _ensure_worker_locked(agent: Any) -> _Worker:
    worker = _workers.get(id(agent))
    if (
        worker is not None
        and worker.thread.is_alive()
        and worker.agent is agent
        and not worker.stop.is_set()
    ):
        return worker
    worker = _Worker(agent)
    _workers[id(agent)] = worker
    worker.thread.start()
    return worker


def _ensure_worker(agent: Any, *, require_registered: bool = False) -> _Worker | None:
    if require_registered:
        # Strict lock order: _state -> _worker_lock (matches unregister_child).
        with _state:
            if not any(row[2] is agent for row in _children):
                return None
            with _worker_lock:
                return _ensure_worker_locked(agent)
    with _worker_lock:
        return _ensure_worker_locked(agent)


def _enqueue_worker_item(agent: Any, conn: _Conn, item: dict) -> str | None:
    """Atomically check registration, obtain/start a live worker, and enqueue *item*.

    Returns ``None`` on success, else a public error code to send outside the locks.
    Strict lock order: ``_state -> _worker_lock`` (matches ``unregister_child``).
    """
    with _state:
        if conn.unregistered or not any(row[2] is agent for row in _children):
            return "lease_revoked"
        with _worker_lock:
            worker = _ensure_worker_locked(agent)
            try:
                worker.queue.put_nowait(item)
            except queue.Full:
                return "session_tool_unavailable"
    return None


def _is_web_cua_tool(name: Any) -> bool:
    from agent.transports.delegated_mcp_tools import WEB_CUA_MCP_TOOLS

    return name in WEB_CUA_MCP_TOOLS


def _enqueue_call(conn: _Conn, frame: dict) -> None:
    agent = conn.agent()
    if agent is None or conn.unregistered:
        _error(conn, frame.get("id"), "lease_revoked")
        return
    arguments = frame.get("arguments")
    if not isinstance(arguments, dict):
        arguments = {}
    name = frame.get("name")
    item = {
        "conn": conn,
        "id": frame.get("id"),
        "name": name,
        "arguments": arguments,
        "lease": frame.get("lease"),
        "cancel": threading.Event(),
        "commit_lock": threading.Lock(),
        "committed": False,
        "aborted": False,
        "deadline_monotonic": time.monotonic() + _call_timeout_for_agent(
            agent, conn.profile_home, name,
        ),
        "done": False,
    }
    if conn.background_review and not conn.background_review_authorized:
        from agent.transports.delegated_mcp_tools import tool_error

        label = name if isinstance(name, str) else "unknown"
        _result(conn, frame.get("id"), ok=True, text=tool_error(label, "caller_forbidden"))
        return
    from agent.transports.background_review_mcp import is_background_review_context

    is_review = conn.background_review or is_background_review_context(
        agent, getattr(agent, "_delegated_mcp_lease", None),
    )
    if not is_review:
        if name == "secret_capture":
            _start_secret_capture(agent, item)
            return
        if name in REMOTE_NODE_MCP_TOOLS:
            _enqueue_remote_call(agent, conn, item)
            return
        if _is_web_cua_tool(name):
            _enqueue_web_call(agent, conn, item)
            return
    err = _enqueue_worker_item(agent, conn, item)
    if err is not None:
        _error(conn, frame.get("id"), err)


def _handle_line(conn: _Conn, line: bytes) -> None:
    try:
        frame = json.loads(line.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        _error(conn, None, "bootstrap_rejected", direct=True)
        _drop(conn)
        return
    if not isinstance(frame, dict):
        _error(conn, None, "bootstrap_rejected", direct=True)
        _drop(conn)
        return
    if not conn.ready:
        if frame.get("type") != "hello":
            _error(conn, None, "bootstrap_rejected", direct=True)
            _drop(conn)
            return
        _hello(conn, frame)
        return
    if frame.get("type") == "tool_cancel":
        _abort_call(conn, frame.get("id"))
        return
    if frame.get("type") == "tool_call":
        _enqueue_call(conn, frame)


def _fail_frame(conn: _Conn) -> None:
    _error(conn, None, "frame_too_large", direct=True)
    _drop(conn)


def _read_conn(conn: _Conn) -> None:
    try:
        _read_conn_body(conn)
    except Exception:
        # One bad frame must not kill the process-wide accept loop.
        _drop(conn)


def _read_conn_body(conn: _Conn) -> None:
    if conn.closed:
        return
    if conn.rejected:
        try:
            chunk = conn.sock.recv(65536)
        except BlockingIOError:
            return
        except TimeoutError:
            return
        except OSError:
            _drop(conn)
            return
        _drop(conn)
        return
    try:
        chunk = conn.sock.recv(65536)
    except BlockingIOError:
        return
    except TimeoutError:
        return
    except OSError:
        _drop(conn)
        return
    if not chunk:
        _drop(conn)
        return
    conn.buf.extend(chunk)
    if b"\n" not in conn.buf and len(conn.buf) > MAX_FRAME_BYTES:
        _fail_frame(conn)
        return
    while b"\n" in conn.buf and not conn.closed:
        index = conn.buf.find(b"\n")
        if index > MAX_FRAME_BYTES:
            _fail_frame(conn)
            return
        line = bytes(conn.buf[:index])
        del conn.buf[: index + 1]
        if not line:
            continue
        _handle_line(conn, line)


def _accept(runtime: _Runtime) -> None:
    try:
        sock, _addr = runtime.sock.accept()
    except OSError:
        return
    # accept does not inherit the listener's O_NONBLOCK. A blocking send on
    # this fd would stall every other child on the demux thread.
    try:
        sock.setblocking(False)
    except OSError:
        try:
            sock.close()
        except OSError:
            pass
        return
    uid = _peer_uid(sock)
    if uid is None or uid != os.geteuid():
        # Keep the fd until the peer writes, then close with no reply. An
        # immediate close resets the peer instead of an empty read.
        conn = _Conn(sock)
        conn.rejected = True
        with _conn_lock:
            _conns.append(conn)
        return
    conn = _Conn(sock)
    with _conn_lock:
        _conns.append(conn)


def _drain_conn(conn: _Conn) -> None:
    while not conn.closed:
        if conn.pending:
            data = conn.pending
        else:
            try:
                data = conn.outbox.get_nowait()
            except queue.Empty:
                return
        if not _apply_send(conn, data):
            return


def _drain_all() -> None:
    with _conn_lock:
        conns = list(_conns)
    for conn in conns:
        if conn.closed:
            continue
        try:
            _drain_conn(conn)
        except Exception:
            _drop(conn)


def _demux(runtime: _Runtime) -> None:
    while not runtime.stop.is_set():
        _drain_all()
        if runtime.stop.is_set():
            break
        with _conn_lock:
            conns = [conn for conn in _conns if not conn.closed]
        watching = [runtime.sock, *[conn.sock for conn in conns]]
        try:
            readable, _writeable, _errors = select.select(watching, [], [], 0.05)
        except (OSError, ValueError):
            if runtime.stop.is_set():
                break
            continue
        if runtime.stop.is_set():
            break
        if runtime.sock in readable:
            try:
                _accept(runtime)
            except Exception:
                continue
        for conn in conns:
            if conn.closed or conn.sock not in readable:
                continue
            _read_conn(conn)


def _dispatch_lock(agent: Any) -> threading.Lock:
    lock = getattr(agent, "_delegated_mcp_dispatch_lock", None)
    if type(lock) is not type(threading.Lock()):
        lock = threading.Lock()
        agent._delegated_mcp_dispatch_lock = lock
    return lock


def _invoke_session_tool(lease: Any, name: Any, arguments: Any, call_controls: Any = None) -> str:
    from agent.transports.delegated_mcp_tools import invoke_session_tool

    return invoke_session_tool(name, arguments, lease, call_controls=call_controls)


def _slot_key(lease: Any) -> tuple[str, str]:
    return (str(getattr(lease, "home_key", "") or ""), str(getattr(lease, "session_id", "") or ""))


def claim_secret_prompt(home_key: str, session_id: str, item: dict) -> bool:
    key = (home_key, session_id)
    with _secret_slot_lock:
        if key in _secret_slots:
            return False
        _secret_slots[key] = item
        return True


def release_secret_prompt(home_key: str, session_id: str, item: dict | None = None) -> None:
    key = (home_key, session_id)
    with _secret_slot_lock:
        current = _secret_slots.get(key)
        if item is None or current is item:
            _secret_slots.pop(key, None)


def reset_secret_prompt_slots() -> None:
    with _secret_slot_lock:
        _secret_slots.clear()
    with _active_call_lock:
        _active_calls.clear()
        _lease_calls.clear()


def _track_call(conn: _Conn, item: dict) -> None:
    with _active_call_lock:
        _active_calls.setdefault(id(conn), []).append(item)
        token = item.get("lease")
        if isinstance(token, str) and token:
            _lease_calls.setdefault(token, []).append(item)


def _untrack_call(conn: _Conn, item: dict) -> None:
    with _active_call_lock:
        rows = _active_calls.get(id(conn), [])
        if item in rows:
            rows.remove(item)
        if not rows:
            _active_calls.pop(id(conn), None)
        token = item.get("lease")
        if isinstance(token, str):
            bound = _lease_calls.get(token, [])
            if item in bound:
                bound.remove(item)
            if not bound:
                _lease_calls.pop(token, None)


def _abort_locked(item: dict) -> None:
    """Mark the call aborted under ``commit_lock``. Never takes ``_env_write_lock``.

    A write that already set ``committed`` is left alone: the caller must return
    that result instead of ``tool_timeout``.
    """
    lock = item.get("commit_lock")
    cancel = item.get("cancel")
    if not isinstance(lock, type(threading.Lock())):
        item["aborted"] = True
        if isinstance(cancel, threading.Event):
            cancel.set()
        return
    with lock:
        if item.get("committed"):
            return
        item["aborted"] = True
        if isinstance(cancel, threading.Event):
            cancel.set()


def abort_calls_for_lease(token: str) -> None:
    """Abort every open call bound to a revoked lease token."""
    if not isinstance(token, str) or not token:
        return
    with _active_call_lock:
        rows = list(_lease_calls.get(token, []))
    for item in rows:
        _abort_locked(item)


def _abort_call(conn: _Conn, call_id: Any) -> None:
    with _active_call_lock:
        rows = list(_active_calls.get(id(conn), []))
    for item in rows:
        if item.get("id") == call_id:
            _abort_locked(item)


def _abort_conn_calls(conn: _Conn) -> None:
    with _active_call_lock:
        rows = list(_active_calls.get(id(conn), []))
    for item in rows:
        _abort_locked(item)


def _secret_prompt_busy(conn: _Conn, call_id: Any) -> None:
    _result(conn, call_id, ok=True, text=json.dumps(
        {"error": "secret_prompt_in_progress", "tool": "secret_capture"},
        ensure_ascii=False,
    ))


def _validated_secret_lease(agent: Any, item: dict):
    from agent.delegated_mcp_scope import DelegatedMcpLeaseError, validate_lease

    try:
        expected_home_key = _expected_home_key_for_conn(item["conn"], agent)
        lease = validate_lease(
            item["lease"], expected_host_id=HOST_ID, expected_home_key=expected_home_key,
        )
    except DelegatedMcpLeaseError:
        _error(item["conn"], item["id"], "lease_revoked")
        return None
    ref = lease.agent_ref()
    if ref is None or getattr(ref, "_current_turn_id", None) != lease.turn_id:
        _error(item["conn"], item["id"], "lease_revoked")
        return None
    if ref is not agent:
        _error(item["conn"], item["id"], "session_mismatch")
        return None
    return lease


def _start_secret_capture(agent: Any, item: dict) -> None:
    """Run secret_capture off the worker lock so other session tools keep moving."""
    lease = _validated_secret_lease(agent, item)
    if lease is None:
        return
    home_key, session_id = _slot_key(lease)
    if not claim_secret_prompt(home_key, session_id, item):
        _secret_prompt_busy(item["conn"], item["id"])
        return
    item["slot"] = (home_key, session_id)
    _track_call(item["conn"], item)
    worker = threading.Thread(
        target=_secret_capture_thread, args=(agent, item, lease), daemon=True,
        name="delegated-secret-capture",
    )
    try:
        worker.start()
    except (RuntimeError, OSError):
        logger.debug("secret capture thread failed to start", exc_info=True)
        _untrack_call(item["conn"], item)
        release_secret_prompt(home_key, session_id, item)
        _error(item["conn"], item["id"], "session_tool_unavailable")


def _secret_capture_thread(agent: Any, item: dict, lease: Any) -> None:
    conn = item["conn"]
    call_id = item["id"]
    box: dict[str, Any] = {}
    finished = threading.Event()
    controls = {
        "cancel": item["cancel"],
        "commit_lock": item["commit_lock"],
        "state": item,
    }

    def _body() -> None:
        try:
            if item["cancel"].is_set():
                return
            box["text"] = _invoke_session_tool(lease, item["name"], item["arguments"], controls)
        except Exception:  # health: allow BLE001 -- the public result must not include the exception text
            logger.debug("secret capture call failed", exc_info=True)
            box["error"] = "session_tool_unavailable"
        finally:
            with item["commit_lock"]:
                item["done"] = True
            finished.set()

    body = threading.Thread(target=_body, daemon=True, name="delegated-secret-body")
    try:
        try:
            body.start()
        except (RuntimeError, OSError):
            logger.debug("secret capture body failed to start", exc_info=True)
            _error(conn, call_id, "session_tool_unavailable")
            return
        deadline = item.get("deadline_monotonic")
        remaining = SECRET_CAPTURE_TIMEOUT_S
        if isinstance(deadline, (int, float)) and not isinstance(deadline, bool):
            remaining = deadline - time.monotonic()
        if remaining <= 0 or not finished.wait(remaining):
            _abort_locked(item)
            finished.wait(5.0)
        text = box.get("text")
        if isinstance(text, str):
            _result(conn, call_id, ok=True, text=text)
            return
        with item["commit_lock"]:
            committed = bool(item.get("committed"))
        if committed:
            finished.wait(1.0)
            text = box.get("text")
            if isinstance(text, str):
                _result(conn, call_id, ok=True, text=text)
                return
            _result(conn, call_id, ok=False, text="session_tool_unavailable")
            return
        if item.get("aborted") or item["cancel"].is_set():
            _result(conn, call_id, ok=False, text="tool_timeout")
            return
        _result(conn, call_id, ok=False, text="session_tool_unavailable")
    finally:
        _untrack_call(conn, item)
        home_key, session_id = item.get("slot") or ("", "")
        release_secret_prompt(home_key, session_id, item)


def _publish_call_cancel(agent: Any, lease: Any, cancel: threading.Event) -> None:
    """Hand this call's event to the body before the tool runs."""
    for owner in (agent, lease):
        if owner is None:
            continue
        try:
            setattr(owner, _CANCEL_ATTR, cancel)
        except (AttributeError, TypeError):
            continue


def _clear_call_cancel(agent: Any, lease: Any, cancel: threading.Event) -> None:
    for owner in (agent, lease):
        if owner is None:
            continue
        try:
            if getattr(owner, _CANCEL_ATTR, None) is cancel:
                setattr(owner, _CANCEL_ATTR, None)
        except (AttributeError, TypeError):
            continue


class _RemoteExecutor:
    """Per-agent bounded executor for off-lock session tools (remote_* and browser/CUA)."""

    def __init__(
        self,
        *,
        name: str = "remote",
        workers: int = REMOTE_EXECUTOR_WORKERS,
        queue_cap: int = REMOTE_EXECUTOR_QUEUE_CAP,
    ) -> None:
        self.queue: queue.Queue[Any] = queue.Queue(maxsize=queue_cap)
        self.stop = threading.Event()
        self.workers = [
            threading.Thread(
                target=self._worker, daemon=True, name=f"delegated-{name}-{i}",
            )
            for i in range(workers)
        ]
        for worker in self.workers:
            worker.start()

    def submit(self, job: Any) -> bool:
        if self.stop.is_set():
            return False
        try:
            self.queue.put_nowait(job)
            return True
        except queue.Full:
            return False

    def _worker(self) -> None:
        while not self.stop.is_set():
            try:
                job = self.queue.get(timeout=0.2)
            except queue.Empty:
                continue
            if job is None:
                return
            try:
                job()
            except Exception:  # health: allow BLE001 -- one bad remote job must not kill the worker
                logger.debug("delegated remote job failed", exc_info=True)


_remote_executor_lock = threading.Lock()


def _executor_for(
    agent: Any, attr: str, *, name: str, workers: int, queue_cap: int
) -> _RemoteExecutor:
    executor = getattr(agent, attr, None)
    if isinstance(executor, _RemoteExecutor):
        return executor
    with _remote_executor_lock:
        executor = getattr(agent, attr, None)
        if not isinstance(executor, _RemoteExecutor):
            executor = _RemoteExecutor(name=name, workers=workers, queue_cap=queue_cap)
            try:
                setattr(agent, attr, executor)
                import weakref
                try:
                    weakref.finalize(agent, executor.stop.set)
                except TypeError:
                    pass
            except (AttributeError, TypeError):
                pass
        return executor


def _remote_executor_for(agent: Any) -> _RemoteExecutor:
    return _executor_for(
        agent, "_delegated_mcp_remote_executor",
        name="remote", workers=REMOTE_EXECUTOR_WORKERS, queue_cap=REMOTE_EXECUTOR_QUEUE_CAP,
    )


def _web_executor_for(agent: Any) -> _RemoteExecutor:
    return _executor_for(
        agent, "_delegated_mcp_web_executor",
        name="web", workers=WEB_EXECUTOR_WORKERS, queue_cap=WEB_EXECUTOR_QUEUE_CAP,
    )


def _enqueue_remote_call(agent: Any, conn: _Conn, item: dict) -> None:
    """Validate, track, then run a remote tool off _dispatch_lock on the bounded executor."""
    lease = _validated_secret_lease(agent, item)
    if lease is None:
        return
    _track_call(conn, item)
    executor = _remote_executor_for(agent)
    if not executor.submit(lambda: _run_remote_call(agent, item, lease)):
        _untrack_call(conn, item)
        _result(conn, item["id"], ok=False, text="remote_busy")


def _enqueue_web_call(agent: Any, conn: _Conn, item: dict) -> None:
    """Validate, track, then run a browser/CUA tool off _dispatch_lock on its bounded executor."""
    lease = _validated_secret_lease(agent, item)
    if lease is None:
        return
    _track_call(conn, item)
    executor = _web_executor_for(agent)
    if not executor.submit(lambda: _run_web_call(agent, item, lease)):
        _untrack_call(conn, item)
        _result(conn, item["id"], ok=False, text="browser_busy")


def _run_remote_call(agent: Any, item: dict, lease: Any) -> None:
    _run_offlock_call(agent, item, lease, thread_name="delegated-remote-call")


def _run_web_call(agent: Any, item: dict, lease: Any) -> None:
    _run_offlock_call(agent, item, lease, thread_name="delegated-web-call")


def _run_offlock_call(agent: Any, item: dict, lease: Any, *, thread_name: str) -> None:
    conn = item["conn"]
    call_id = item["id"]
    cancel = item["cancel"]
    commit_lock = item["commit_lock"]
    box: dict[str, Any] = {}
    done = threading.Event()
    try:
        def _invoke() -> None:
            from tools.context import call_cancel_scope

            try:
                if cancel.is_set():
                    return
                with call_cancel_scope(cancel, commit_lock=commit_lock, state=item):
                    box["text"] = _invoke_session_tool(lease, item["name"], item["arguments"])
                if cancel.is_set():
                    with commit_lock:
                        committed = bool(item.get("committed"))
                    if not committed:
                        return
            except Exception as exc:  # health: allow BLE001 -- public result never includes the exception text; worker still sets done
                box["error"] = exc
            finally:
                done.set()

        def _body() -> None:
            lease.context.copy().run(_invoke)

        threading.Thread(target=_body, daemon=True, name=thread_name).start()
        deadline = item.get("deadline_monotonic")
        if not isinstance(deadline, (int, float)) or isinstance(deadline, bool):
            deadline = time.monotonic() + _call_timeout_for_agent(
                agent, conn.profile_home, item.get("name"),
            )
        while not done.is_set() and not cancel.is_set():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            done.wait(timeout=min(0.05, remaining))
        if cancel.is_set() or not done.is_set():
            _abort_locked(item)
            done.wait(5.0)
            with commit_lock:
                committed = bool(item.get("committed"))
            if not committed:
                _result(conn, call_id, ok=False, text="tool_timeout")
                return
            if not done.is_set():
                done.wait(5.0)
        if "error" in box:
            _result(conn, call_id, ok=False, text="session_tool_unavailable")
            return
        text = box.get("text")
        if text is None:
            text = ""
        _result(conn, call_id, ok=True, text=text if isinstance(text, str) else str(text))
    finally:
        _untrack_call(conn, item)


def _worker_main(worker: _Worker) -> None:
    try:
        while not worker.stop.is_set():
            try:
                item = worker.queue.get(timeout=0.2)
            except queue.Empty:
                continue
            if item is None:
                return
            agent = worker.agent
            if agent is None:
                return
            _run_call(agent, item)
    finally:
        owner = worker.agent
        if owner is not None:
            with _worker_lock:
                if _workers.get(id(owner)) is worker:
                    _workers.pop(id(owner), None)
        worker.agent = None


def _run_call(agent: Any, item: dict) -> None:
    lock = _dispatch_lock(agent)
    lock.acquire()
    lease = None
    cancel: threading.Event | None = None
    try:
        conn = item["conn"]
        call_id = item["id"]
        if conn.unregistered or not _is_child_registered(agent):
            _error(conn, call_id, "lease_revoked")
            return
        if conn.background_review and not conn.background_review_authorized:
            from agent.transports.delegated_mcp_tools import tool_error

            label = item["name"] if isinstance(item["name"], str) else "unknown"
            _result(conn, call_id, ok=True, text=tool_error(label, "caller_forbidden"))
            return
        try:
            from agent.delegated_mcp_scope import DelegatedMcpLeaseError, validate_lease

            expected_home_key = _expected_home_key_for_conn(conn, agent)
            lease = validate_lease(
                item["lease"], expected_host_id=HOST_ID, expected_home_key=expected_home_key,
            )
        except DelegatedMcpLeaseError:
            _error(conn, call_id, "lease_revoked")
            return
        ref = lease.agent_ref()
        if ref is None or getattr(ref, "_current_turn_id", None) != lease.turn_id:
            _error(conn, call_id, "lease_revoked")
            return
        if ref is not agent:
            _error(conn, call_id, "session_mismatch")
            return
        box: dict[str, Any] = {}
        done = threading.Event()
        cancel = item["cancel"]
        commit_lock = item["commit_lock"]
        # Publish before invoke. The body waits on this Event; clearing the
        # attribute afterward does not unset the Event it already holds.
        _publish_call_cancel(agent, lease, cancel)
        _track_call(conn, item)
        # Re-check after tracking so an unregister between validate_lease and
        # _track_call cannot dispatch against a still-live lease.
        if conn.unregistered or not _is_child_registered(agent):
            _abort_locked(item)
            _error(conn, call_id, "lease_revoked")
            return

        def _body() -> None:
            from tools.context import call_cancel_scope

            try:
                if cancel.is_set():
                    return
                with call_cancel_scope(cancel, commit_lock=commit_lock, state=item):
                    if conn.background_review:
                        from agent.transports.background_review_mcp import invoke_background_review_tool

                        box["text"] = invoke_background_review_tool(
                            item["name"],
                            item["arguments"],
                            lease,
                            expected_home_key=expected_home_key,
                        )
                    else:
                        box["text"] = _invoke_session_tool(lease, item["name"], item["arguments"])
                if cancel.is_set():
                    with commit_lock:
                        committed = bool(item.get("committed"))
                    if not committed:
                        return
            except Exception as exc:
                box["error"] = exc
            finally:
                done.set()

        threading.Thread(target=_body, daemon=True).start()
        deadline = item.get("deadline_monotonic")
        if not isinstance(deadline, (int, float)) or isinstance(deadline, bool):
            deadline = time.monotonic() + _call_timeout_for_agent(
                agent, conn.profile_home, item.get("name"),
            )
        while not done.is_set() and not cancel.is_set():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            done.wait(timeout=min(0.05, remaining))
        if cancel.is_set() or not done.is_set():
            _abort_locked(item)
            done.wait(5.0)
            with commit_lock:
                committed = bool(item.get("committed"))
            if not committed:
                _result(conn, call_id, ok=False, text="tool_timeout")
                return
            if not done.is_set():
                done.wait(5.0)
        if "error" in box:
            _result(conn, call_id, ok=False, text="session_tool_unavailable")
            return
        text = box.get("text")
        if not isinstance(text, str):
            text = "" if text is None else str(text)
        _result(conn, call_id, ok=True, text=text)
    finally:
        _untrack_call(item["conn"], item)
        if cancel is not None:
            _clear_call_cancel(agent, lease, cancel)
        lock.release()


def enqueue_lease_frame(agent: Any, lease: Any, *, clear: bool) -> None:
    """Unicast one lease frame. A full writer queue drops the frame and does not raise.

    A clear also aborts open captures bound to that lease before the frame is queued.
    """
    token = getattr(lease, "token", None)
    if clear and isinstance(token, str):
        abort_calls_for_lease(token)
    if not isinstance(token, str):
        return
    payload = {"type": "lease_clear" if clear else "lease_set", "lease": token}
    data = (json.dumps(payload) + "\n").encode()
    with _conn_lock:
        conns = list(_conns)
    for conn in conns:
        if conn.closed or conn.agent() is not agent:
            continue
        if conn.background_review and not conn.background_review_authorized:
            continue
        try:
            conn.outbox.put_nowait(data)
        except queue.Full:
            continue


def _notify_stdio_lease_set(agent: Any, lease: Any) -> None:
    enqueue_lease_frame(agent, lease, clear=False)


def _notify_stdio_lease_clear(agent: Any, lease: Any) -> None:
    token = getattr(lease, "token", None)
    if isinstance(token, str):
        abort_calls_for_lease(token)
    enqueue_lease_frame(agent, lease, clear=True)


class _ClientFrameTooLarge(Exception):
    """The serialized tool_call frame exceeds the client-side 512 KiB cap."""


def _connect_unix_socket(sock: socket.socket, path: str) -> None:
    """Connect ``sock`` to ``path``, using a dir-fd alias on Linux when ``sun_path`` overflows.

    When the encoded pathname exceeds Linux's 107-byte ``sun_path`` limit, open
    the parent directory with ``O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC``, verify
    ownership and ``0o700`` mode, verify the exact basename is a ``0o600`` socket
    we own via ``lstat``, and connect through ``/proc/self/fd/<dir_fd>/<basename>``.
    """
    encoded = os.fsencode(path)
    if b"\x00" in encoded:
        raise OSError(errno.EINVAL, "Invalid socket path")
    if not sys.platform.startswith("linux") or len(encoded) <= _LINUX_UNIX_PATH_MAX_BYTES:
        sock.connect(path)
        return
    if encoded.endswith(b"/"):
        raise OSError(errno.EINVAL, "Invalid socket path")
    parent_bytes, name_bytes = os.path.split(encoded)
    if not parent_bytes or not name_bytes or name_bytes in (b".", b".."):
        raise OSError(errno.EINVAL, "Invalid socket path")
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)
    if not (flags & os.O_NOFOLLOW) or not (flags & os.O_DIRECTORY):
        raise OSError(errno.ENOTSUP, "Directory descriptor flags unavailable")
    dir_fd = os.open(parent_bytes, flags)
    try:
        dir_st = os.fstat(dir_fd)
        if (
            not stat.S_ISDIR(dir_st.st_mode)
            or dir_st.st_uid != os.geteuid()
            or stat.S_IMODE(dir_st.st_mode) != 0o700
        ):
            raise OSError(errno.EACCES, "Invalid socket directory")
        sock_st = os.lstat(name_bytes, dir_fd=dir_fd)
        if not _socket_mode_ok(sock_st):
            raise OSError(errno.EACCES, "Invalid socket entry")
        alias = os.fsencode(f"/proc/self/fd/{dir_fd}/") + name_bytes
        if len(alias) > _LINUX_UNIX_PATH_MAX_BYTES:
            raise OSError(errno.ENAMETOOLONG, "Socket basename too long")
        sock.connect(os.fsdecode(alias))
    finally:
        os.close(dir_fd)


class StdioBridgeClient:
    """MCP child side. Connects out; never calls ``acquire_listener``."""

    def __init__(self) -> None:
        self.lease_token: str | None = None
        self.inline_secret_capture = False
        self.remote_nodes_enabled = False
        self.browser_tools: tuple[str, ...] = ()
        self.browser_tools_enabled = False
        self.browser_cdp_enabled = False
        self.computer_use_enabled = False
        self.background_review = False
        self.background_review_tools: tuple[str, ...] = ()
        self.background_review_tool_specs: tuple[dict[str, Any], ...] = ()
        self.tool_timeouts: dict[str, float] = {}
        # Recent frames only: this client outlives every individual call, and the
        # diagnostic history must not grow with the session.
        self.frames: list[dict] = []
        self._sock: socket.socket | None = None
        self._buf = bytearray()
        self._stop = threading.Event()
        self._reader: threading.Thread | None = None
        self._send_lock = threading.Lock()
        self._wait_lock = threading.Lock()
        self._waiters: dict[str, dict[str, Any]] = {}
        self._seq = 0

    def connect(self, timeout: float, *, background_review: bool = False) -> bool:
        global _stdio_client_for_tests
        path = os.environ.get(SOCKET_ENV) or ""
        secret = os.environ.get(BOOTSTRAP_ENV) or ""
        if not path or not secret:
            return False
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(timeout)
        try:
            _connect_unix_socket(sock, path)
        except OSError:
            sock.close()
            return False
        with self._wait_lock:
            self._sock = sock
            self._stop.clear()
        try:
            hello_frame: dict[str, Any] = {"type": "hello", "bootstrap": secret, "pid": os.getpid()}
            if background_review:
                hello_frame["background_review"] = True
            self._write(hello_frame)
            frame = self._read_one()
        except (OSError, json.JSONDecodeError, UnicodeError, ValueError):
            self.close()
            return False
        if not isinstance(frame, dict) or frame.get("type") != "hello_ok":
            self.close()
            return False
        self.background_review = frame.get("background_review") is True
        raw_review_tools = frame.get("background_review_tools")
        self.background_review_tools = (
            tuple(name for name in raw_review_tools if isinstance(name, str))
            if isinstance(raw_review_tools, list) else ()
        )
        raw_review_specs = frame.get("background_review_tool_specs")
        self.background_review_tool_specs = (
            tuple(
                item for item in raw_review_specs
                if isinstance(item, dict)
                and isinstance(item.get("name"), str)
                and isinstance(item.get("description"), str)
                and isinstance(item.get("parameters"), dict)
            )
            if isinstance(raw_review_specs, list) else ()
        )
        self.inline_secret_capture = frame.get("inline_secret_capture") is True
        self.remote_nodes_enabled = frame.get("remote_nodes_enabled") is True
        self.browser_tools_enabled = frame.get("browser_tools_enabled") is True
        self.browser_cdp_enabled = frame.get("browser_cdp_enabled") is True
        self.computer_use_enabled = frame.get("computer_use_enabled") is True
        raw_browser_tools = frame.get("browser_tools")
        if isinstance(raw_browser_tools, list):
            # Strictly obey the parent's per-tool list when present (including an empty one).
            self.browser_tools = tuple(
                name for name in raw_browser_tools if isinstance(name, str)
            )
        else:
            # Backwards-compatible fallback for an older parent that only sends the booleans.
            fallback: list[str] = []
            if self.browser_tools_enabled:
                fallback.extend(("browser_exec", "browser_vault"))
            if self.browser_cdp_enabled:
                fallback.extend(("browser_cdp", "browser_dialog"))
            self.browser_tools = tuple(fallback)
        self.tool_timeouts = _tool_timeouts_from_hello(frame)
        self._note_lease(frame)
        self._remember_frame(frame)
        sock.settimeout(0.2)
        self._reader = threading.Thread(
            target=self._read_loop, name="delegated-mcp-client", daemon=True,
        )
        self._reader.start()
        _stdio_client_for_tests = self
        return True

    def begin_tool_call(self) -> dict[str, Any] | None:
        """Allocate a call id and register its send/cancel state before any worker starts."""
        with self._wait_lock:
            if self._sock is None or self._stop.is_set():
                return None
            self._seq += 1
            call_id = str(self._seq)
            state = {
                "id": call_id,
                "sent": False,
                "cancelled": False,
                "event": threading.Event(),
                "frame": None,
            }
            self._waiters[call_id] = state
            return state

    def tool_call(
        self,
        name: str,
        arguments: dict,
        *,
        timeout: float,
        on_started=None,
        call_state=None,
        cancel_on_timeout: bool = False,
    ) -> str:
        state = call_state if isinstance(call_state, dict) and isinstance(call_state.get("id"), str) else None
        if state is None:
            state = self.begin_tool_call()
        if state is None:
            return json.dumps({"error": "session_tool_unavailable", "tool": name})
        call_id = state["id"]
        if callable(on_started):
            try:
                on_started(call_id)
            except Exception:  # health: allow BLE001 -- a start hook must not block the call
                logger.debug("tool call start hook failed", exc_info=True)
        try:
            try:
                sent = self._transmit_tool_call(state, name, arguments)
            except _ClientFrameTooLarge:
                return json.dumps({"error": "invalid_arguments", "tool": name})
            except OSError:
                return json.dumps({"error": "session_tool_unavailable", "tool": name})
            if not sent:
                return json.dumps({"error": "tool_timeout", "tool": name})
            answered = state["event"].wait(timeout)
            if cancel_on_timeout and not answered and state.get("frame") is None:
                self._send_cancel_state(state, call_id)
            with self._wait_lock:
                self._waiters.pop(call_id, None)
                frame = state.get("frame")
        finally:
            # Always retire the waiter: a write error, timeout, or late frame
            # must not keep per-call state alive for the rest of the session.
            self._drop_waiter(call_id)
        if not frame:
            if not answered:
                return json.dumps({"error": "tool_timeout", "tool": name})
            return json.dumps({"error": "session_tool_unavailable", "tool": name})
        if frame.get("type") == "error":
            code = frame.get("code") or "session_tool_unavailable"
            return json.dumps({"error": code, "tool": name})
        if frame.get("ok") is True:
            text = frame.get("text")
            return text if isinstance(text, str) else ""
        text = frame.get("text")
        code = text if isinstance(text, str) and text else "session_tool_unavailable"
        return json.dumps({"error": code, "tool": name})

    def _send_cancel_state(self, state: dict[str, Any], call_id: str) -> None:
        event = state.get("event")
        try:
            with self._send_lock:
                state["cancelled"] = True
                if state.get("sent") is not True:
                    return
                sock = self._sock
                if sock is None:
                    return
                data = (json.dumps({"type": "tool_cancel", "id": call_id}) + "\n").encode()
                sock.sendall(data)
        except OSError:
            return
        finally:
            if isinstance(event, threading.Event):
                event.set()

    def cancel_tool_call(self, call_id: str) -> None:
        """Cancel one call. ``tool_cancel`` is sent only after ``tool_call``, under ``_send_lock``."""
        if not isinstance(call_id, str):
            return
        with self._wait_lock:
            state = self._waiters.get(call_id)
        if not isinstance(state, dict):
            return
        self._send_cancel_state(state, call_id)

    def _transmit_tool_call(self, state: dict[str, Any], name: str, arguments: dict) -> bool:
        """Write ``tool_call`` unless cancellation already won. Caller does not hold ``_send_lock``."""
        payload = {
            "type": "tool_call",
            "id": state["id"],
            "name": name,
            "arguments": arguments if isinstance(arguments, dict) else {},
            "lease": self.lease_token,
        }
        data = (json.dumps(payload) + "\n").encode()
        if len(data) > CLIENT_MAX_FRAME_BYTES:
            raise _ClientFrameTooLarge()
        with self._send_lock:
            if state.get("cancelled"):
                return False
            sock = self._sock
            if sock is None:
                raise OSError("closed")
            sock.sendall(data)
            state["sent"] = True
        return True

    def close(self) -> None:
        with self._wait_lock:
            self._stop.set()
            sock = self._sock
            self._sock = None
            waiters = list(self._waiters.values())
            self._waiters.clear()
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass
        for waiter in waiters:
            waiter["event"].set()
        reader = self._reader
        if reader is not None and reader is not threading.current_thread() and reader.is_alive():
            reader.join(timeout=1)

    def _write(self, payload: dict) -> None:
        data = (json.dumps(payload) + "\n").encode()
        sock = self._sock
        if sock is None:
            raise OSError("closed")
        with self._send_lock:
            sock.sendall(data)

    def _read_one(self) -> Any:
        sock = self._sock
        if sock is None:
            raise OSError("closed")
        while b"\n" not in self._buf:
            chunk = sock.recv(65536)
            if not chunk:
                raise OSError("closed")
            self._buf.extend(chunk)
        line, _, rest = bytes(self._buf).partition(b"\n")
        self._buf = bytearray(rest)
        if not line:
            return self._read_one()
        return json.loads(line.decode("utf-8"))

    def _note_lease(self, frame: dict) -> None:
        kind = frame.get("type")
        token = frame.get("lease")
        if not isinstance(kind, str) or not isinstance(token, str):
            return
        if kind in {"hello_ok", "lease_set"}:
            self.lease_token = token
            return
        if kind == "lease_clear":
            current = self.lease_token
            if isinstance(current, str) and hmac.compare_digest(current, token):
                self.lease_token = None

    def _drop_waiter(self, call_id: str) -> dict[str, Any] | None:
        with self._wait_lock:
            return self._waiters.pop(call_id, None)

    def _remember_frame(self, frame: dict) -> None:
        with self._wait_lock:
            updated = [*self.frames, frame]
            self.frames = (
                updated[-CLIENT_FRAME_HISTORY_MAX:]
                if CLIENT_FRAME_HISTORY_MAX > 0
                else []
            )

    def _on_frame(self, frame: dict) -> None:
        self._remember_frame(frame)
        self._note_lease(frame)
        kind = frame.get("type")
        if not isinstance(kind, str) or kind not in {"tool_result", "error"}:
            return
        call_id = frame.get("id")
        if not isinstance(call_id, str):
            return
        with self._wait_lock:
            waiter = self._waiters.pop(call_id, None)
            if waiter is not None:
                waiter["frame"] = frame
        if waiter is not None:
            waiter["event"].set()

    def _read_loop(self) -> None:
        sock = self._sock
        while not self._stop.is_set() and sock is not None:
            try:
                chunk = sock.recv(65536)
            except TimeoutError:
                continue
            except OSError:
                break
            if not chunk:
                break
            self._buf.extend(chunk)
            while b"\n" in self._buf:
                line, _, rest = bytes(self._buf).partition(b"\n")
                self._buf = bytearray(rest)
                if not line:
                    continue
                try:
                    frame = json.loads(line.decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError):
                    continue
                if isinstance(frame, dict):
                    self._on_frame(frame)
