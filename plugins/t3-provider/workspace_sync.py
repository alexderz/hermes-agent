"""Hermes-to-T3 project and open-session synchronization.

Reads Hermes ``projects.db`` and ``state.db`` through read-only temporary
snapshots, ensures T3 projects and tracked folders without clobbering manual
configuration, and opens Hermes sessions as visible idle T3 threads that spend
zero model tokens.
"""

from __future__ import annotations

import contextlib
import json
import os
import secrets
import sqlite3
import stat
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

try:
    from .config import (
        T3ClientTokenStore,
        _default_hermes_home,
        T3ConfigError,
        T3ProviderConfig,
        T3TokenExpiredError,
        T3TokenPinMismatchError,
        T3TokenRecord,
        T3TokenStoreError,
        T3TokenStorePermissionError,
        build_t3_project_url,
        build_t3_thread_url,
    )
    from .history_seed import build_t3_handoff_context
    from .project_sync import (
        find_hermes_project,
        is_within_root,
        list_hermes_projects,
        normalize_abs_path,
        normalize_strict_abs_path,
        path_forms,
        read_sqlite_snapshot,
    )
    from .projector import _redact_text
    from .rpc_client import (
        T3AuthError,
        T3ConnectionError,
        T3RpcCallError,
        T3RpcClient,
        T3RpcError,
        T3TransportSecurityError,
        _select_track_folders,
        validate_t3_base_url,
    )
except ImportError:  # pragma: no cover - direct / standalone import
    from config import (  # type: ignore[no-redef]
        T3ClientTokenStore,
        _default_hermes_home,
        T3ConfigError,
        T3ProviderConfig,
        T3TokenExpiredError,
        T3TokenPinMismatchError,
        T3TokenRecord,
        T3TokenStoreError,
        T3TokenStorePermissionError,
        build_t3_project_url,
        build_t3_thread_url,
    )
    from history_seed import build_t3_handoff_context  # type: ignore[no-redef]
    from project_sync import (  # type: ignore[no-redef]
        find_hermes_project,
        is_within_root,
        list_hermes_projects,
        normalize_abs_path,
        normalize_strict_abs_path,
        path_forms,
        read_sqlite_snapshot,
    )
    from projector import _redact_text  # type: ignore[no-redef]
    from rpc_client import (  # type: ignore[no-redef]
        T3AuthError,
        T3ConnectionError,
        T3RpcCallError,
        T3RpcClient,
        T3RpcError,
        T3TransportSecurityError,
        _select_track_folders,
        validate_t3_base_url,
    )

__all__ = [
    "SyncedSessionsStore",
    "T3ProjectNotFoundError",
    "T3SessionNotFoundError",
    "T3SyncError",
    "list_project_sessions",
    "list_t3_hosts",
    "load_hermes_session",
    "open_session_in_t3",
    "select_idle_model_selection",
    "select_t3_host",
    "sync_all_projects_to_t3",
    "sync_project_to_t3",
]

_DIR_PERM_MASK = 0o077
_FILE_PERM_MASK = 0o177

_PROVIDER_FALLBACK = {"instanceId": "codex", "model": "default"}


class T3SyncError(RuntimeError):
    """Base error for Hermes-to-T3 workspace sync failures."""


class T3ProjectNotFoundError(T3SyncError):
    """Raised when a Hermes project selector matches no active project."""


class T3SessionNotFoundError(T3SyncError):
    """Raised when a Hermes session id does not exist in the state snapshot."""


# ── Synced-session store ────────────────────────────────────────────────────


class SyncedSessionsStore:
    """Permission-hardened map of ``(host_alias, hermes_session_id)`` to T3 threads."""

    def __init__(self, *, hermes_home: Path | str | None = None) -> None:
        base = Path(hermes_home) if hermes_home is not None else _resolve_home(None)
        self._path = base / "plugin-data" / "t3-provider" / "synced_sessions.json"
        self._dir = self._path.parent

    @property
    def path(self) -> Path:
        return self._path

    @property
    def directory(self) -> Path:
        return self._dir

    @staticmethod
    def _assert_entry(host: str, session_id: str) -> tuple[str, str]:
        if not isinstance(host, str) or not host.strip():
            raise T3TokenStoreError("host alias must be a non-empty string")
        if not isinstance(session_id, str) or not session_id.strip():
            raise T3TokenStoreError("session_id must be a non-empty string")
        return host.strip(), session_id.strip()

    def _assert_dir_permissions(self) -> None:
        if self._dir.is_symlink():
            raise T3TokenStorePermissionError(f"Refusing symlinked session store directory: {self._dir}")
        st = os.lstat(self._dir)
        if not stat.S_ISDIR(st.st_mode):
            raise T3TokenStorePermissionError(f"Session store path is not a directory: {self._dir}")
        mode = stat.S_IMODE(st.st_mode)
        if mode & _DIR_PERM_MASK:
            raise T3TokenStorePermissionError(
                f"Session store directory {self._dir} has insecure permissions {oct(mode)}; expected 0o700"
            )

    def _assert_file_permissions(self) -> None:
        if self._path.is_symlink():
            raise T3TokenStorePermissionError(f"Refusing symlinked session store file: {self._path}")
        st = os.lstat(self._path)
        if not stat.S_ISREG(st.st_mode):
            raise T3TokenStorePermissionError(f"Session store path is not a regular file: {self._path}")
        mode = stat.S_IMODE(st.st_mode)
        if mode & _FILE_PERM_MASK:
            raise T3TokenStorePermissionError(
                f"Session store file {self._path} has insecure permissions {oct(mode)}; expected 0o600"
            )

    def _ensure_secure_dir(self) -> None:
        if self._dir.exists() or self._dir.is_symlink():
            self._assert_dir_permissions()
            return
        self._dir.mkdir(parents=True, exist_ok=True)
        os.chmod(self._dir, 0o700)
        self._assert_dir_permissions()

    def _load_records(self) -> dict[tuple[str, str], dict[str, Any]]:
        if self._dir.exists() or self._dir.is_symlink():
            self._assert_dir_permissions()
        if not self._path.exists() and not self._path.is_symlink():
            return {}
        self._assert_file_permissions()
        try:
            payload = json.loads(self._path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise T3TokenStoreError(f"Failed to read session store {self._path}: {exc}") from exc
        entries = payload.get("sessions") if isinstance(payload, Mapping) else None
        records: dict[tuple[str, str], dict[str, Any]] = {}
        if not isinstance(entries, list):
            return records
        for item in entries:
            if not isinstance(item, Mapping):
                continue
            host = item.get("host")
            session_id = item.get("hermes_session_id")
            if not isinstance(host, str) or not host.strip():
                continue
            if not isinstance(session_id, str) or not session_id.strip():
                continue
            record = {
                "host": host.strip(),
                "hermes_session_id": session_id.strip(),
                "project_id": str(item.get("project_id") or ""),
                "thread_id": str(item.get("thread_id") or ""),
                "environment_id": str(item.get("environment_id") or ""),
                "cwd": str(item.get("cwd") or ""),
                "updated_at": str(item.get("updated_at") or ""),
            }
            if record["thread_id"]:
                records[(record["host"], record["hermes_session_id"])] = record
        return records

    def _write_records(self, records: Mapping[tuple[str, str], Mapping[str, Any]]) -> None:
        self._ensure_secure_dir()
        if self._path.is_symlink():
            raise T3TokenStorePermissionError(f"Refusing to overwrite symlinked session store: {self._path}")
        ordered = sorted(records.values(), key=lambda r: (r["host"], r["hermes_session_id"]))
        payload = json.dumps({"version": 1, "sessions": ordered}, indent=2, sort_keys=True).encode("utf-8")
        payload += b"\n"
        tmp_path = self._dir / f".{self._path.name}.{secrets.token_hex(8)}.tmp"
        fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "wb") as handle:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_path, self._path)
            os.chmod(self._path, 0o600)
        except Exception:  # health: allow BLE001 -- cleanup then re-raise the original failure
            with contextlib.suppress(OSError):
                tmp_path.unlink(missing_ok=True)
            raise
        self._assert_dir_permissions()
        self._assert_file_permissions()

    def get(self, host: str, hermes_session_id: str) -> dict[str, Any] | None:
        key = self._assert_entry(host, hermes_session_id)
        record = self._load_records().get(key)
        return dict(record) if record is not None else None

    def put(
        self,
        host: str,
        hermes_session_id: str,
        *,
        project_id: str,
        thread_id: str,
        environment_id: str,
        cwd: str,
        updated_at: str | None = None,
    ) -> dict[str, Any]:
        key = self._assert_entry(host, hermes_session_id)
        if not isinstance(thread_id, str) or not thread_id.strip():
            raise T3TokenStoreError("thread_id must be a non-empty string")
        records = self._load_records()
        record = {
            "host": key[0],
            "hermes_session_id": key[1],
            "project_id": str(project_id or ""),
            "thread_id": thread_id.strip(),
            "environment_id": str(environment_id or ""),
            "cwd": str(cwd or ""),
            "updated_at": updated_at or datetime.now(UTC).isoformat(),
        }
        records[key] = record
        self._write_records(records)
        return dict(record)

    def delete(self, host: str, hermes_session_id: str) -> bool:
        key = self._assert_entry(host, hermes_session_id)
        records = self._load_records()
        removed = records.pop(key, None) is not None
        if removed:
            self._write_records(records)
        return removed

    def all(self) -> list[dict[str, Any]]:
        records = self._load_records()
        return [dict(records[key]) for key in sorted(records)]


# ── Config/home helpers ─────────────────────────────────────────────────────


def _resolve_home(hermes_home: Path | str | os.PathLike[str] | None) -> Path:
    if hermes_home is not None:
        return Path(hermes_home)
    return Path(_default_hermes_home())


def _resolve_config(config: T3ProviderConfig | Mapping[str, Any] | None) -> T3ProviderConfig:
    if isinstance(config, T3ProviderConfig):
        return config
    raw: Mapping[str, Any] | None = config
    if raw is None:
        try:
            from hermes_cli.config import load_config

            loaded = load_config()
            raw = loaded if isinstance(loaded, Mapping) else None
        except Exception:  # health: allow BLE001 -- optional config load in standalone context
            raw = None
    try:
        return T3ProviderConfig.from_dict(raw)
    except T3ConfigError as exc:
        raise T3SyncError(str(exc)) from exc


def _clean_url(url: str) -> str:
    try:
        return validate_t3_base_url(url)
    except T3TransportSecurityError as exc:
        raise T3SyncError(str(exc)) from exc


def _load_host_record(
    config: T3ProviderConfig,
    token_store: T3ClientTokenStore,
    host: str,
) -> tuple[T3TokenRecord, str]:
    url = config.url_for_host(host)
    if not url:
        raise T3SyncError(f"T3 host {host!r} has no configured URL")
    clean = _clean_url(url)
    try:
        record = token_store.load(host, expected_base_url=clean, check_expiry=True)
    except (T3TokenExpiredError, T3TokenPinMismatchError, T3TokenStoreError) as exc:
        raise T3SyncError(str(exc)) from exc
    if record is None:
        raise T3SyncError(f"T3 host {host!r} is not paired; run `hermes t3 pair --host {host}`")
    return record, clean


def _make_client(
    config: T3ProviderConfig,
    url: str,
    record: T3TokenRecord,
    token_store: T3ClientTokenStore,
    client_factory: Any,
) -> Any:
    factory = client_factory or T3RpcClient
    return factory(
        url,
        access_token=record.access_token,
        connect_timeout_s=config.connect_timeout_s,
        reconnect_max_attempts=1,
        token_store=token_store,
    )


def _scrub_url(url: str | None) -> str | None:
    if not isinstance(url, str) or not url.strip():
        return None
    try:
        from urllib.parse import urlsplit, urlunsplit
    except ImportError:  # pragma: no cover
        return url
    parts = urlsplit(url.strip())
    if "@" not in parts.netloc:
        return url.strip()
    host = parts.hostname or ""
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    try:
        port = parts.port
    except ValueError:
        port = None
    netloc = f"{host}:{port}" if port is not None else host
    return urlunsplit((parts.scheme, netloc, parts.path, parts.query, parts.fragment))


def _default_model_selection(value: Any) -> dict[str, str] | None:
    if not isinstance(value, Mapping):
        return None
    instance_id = value.get("instanceId") or value.get("instance_id")
    model = value.get("model")
    if isinstance(instance_id, str) and instance_id.strip() and isinstance(model, str) and model.strip():
        return {"instanceId": instance_id.strip(), "model": model.strip()}
    return None


def _first_model_slug(models: Any) -> str | None:
    if isinstance(models, str) and models.strip():
        return models.strip()
    if isinstance(models, list):
        for item in models:
            if isinstance(item, str) and item.strip():
                return item.strip()
            if isinstance(item, Mapping):
                for key in ("slug", "id", "model", "name", "value"):
                    value = item.get(key)
                    if isinstance(value, str) and value.strip():
                        return value.strip()
    return None


def select_idle_model_selection(
    project_snapshot: Mapping[str, Any] | None,
    settings: Mapping[str, Any] | None,
    server_config: Mapping[str, Any] | None,
) -> dict[str, str]:
    """Choose a modelSelection for an idle thread without starting any run."""
    for source in (
        project_snapshot.get("defaultModelSelection") if isinstance(project_snapshot, Mapping) else None,
        settings.get("defaultModelSelection") if isinstance(settings, Mapping) else None,
    ):
        selection = _default_model_selection(source)
        if selection is not None:
            return selection
    providers = server_config.get("providers") if isinstance(server_config, Mapping) else None
    if isinstance(providers, list):
        usable: list[tuple[str, str, bool]] = []
        for entry in providers:
            if not isinstance(entry, Mapping):
                continue
            instance = entry.get("instanceId") or entry.get("instance_id") or entry.get("id")
            if not isinstance(instance, str) or not instance.strip():
                continue
            slug = _first_model_slug(entry.get("models"))
            if slug is None:
                continue
            usable.append((instance.strip(), slug, entry.get("enabled") is not False))
        for instance, slug, enabled in usable:
            if enabled and not instance.endswith("-hermes"):
                return {"instanceId": instance, "model": slug}
        if usable:
            return {"instanceId": usable[0][0], "model": usable[0][1]}
    return dict(_PROVIDER_FALLBACK)


# ── Session readers ─────────────────────────────────────────────────────────


def _columns(conn: sqlite3.Connection, table: str) -> set[str]:
    try:
        rows = conn.execute(f"PRAGMA table_info({table})").fetchall()
    except sqlite3.Error:
        return set()
    return {str(row["name"]) for row in rows if row["name"]}


def _as_bool(value: Any) -> bool:
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes"}
    return bool(value)


def _decode_tool_calls(raw: Any) -> Any:
    if not isinstance(raw, str) or not raw.strip():
        return raw if isinstance(raw, list) else None
    try:
        decoded = json.loads(raw)
    except (ValueError, TypeError):
        return None
    return decoded if isinstance(decoded, list) else None


def _load_messages(conn: sqlite3.Connection, session_id: str) -> list[dict[str, Any]]:
    cols = _columns(conn, "messages")
    if not cols or "session_id" not in cols:
        return []
    wanted = [c for c in ("id", "role", "content", "tool_calls", "tool_name", "active") if c in cols]
    if "role" not in wanted:
        return []
    order = "id ASC" if "id" in cols else "rowid ASC"
    active_clause = " AND COALESCE(active, 1) = 1" if "active" in cols else ""
    rows = conn.execute(
        f"SELECT {', '.join(wanted)} FROM messages WHERE session_id = ?{active_clause} ORDER BY {order}",
        (session_id,),
    ).fetchall()
    messages: list[dict[str, Any]] = []
    for row in rows:
        messages.append(
            {
                "id": row["id"] if "id" in row.keys() else None,
                "role": row["role"] if "role" in row.keys() else "",
                "content": row["content"] if "content" in row.keys() else "",
                "tool_calls": _decode_tool_calls(row["tool_calls"]) if "tool_calls" in row.keys() else None,
                "tool_name": row["tool_name"] if "tool_name" in row.keys() else None,
                "active": row["active"] if "active" in row.keys() else 1,
            }
        )
    return messages


def _session_dict(row: sqlite3.Row, cols: set[str]) -> dict[str, Any]:
    def get(name: str, default: Any = None) -> Any:
        return row[name] if name in cols else default

    return {
        "id": str(get("id") or "").strip(),
        "source": str(get("source") or "").strip(),
        "title": str(get("title") or "").strip(),
        "cwd": str(get("cwd") or "").strip(),
        "project_id": str(get("project_id") or "").strip(),
        "archived": _as_bool(get("archived", 0)),
        "hidden": _as_bool(get("hidden", 0)),
        "parent_session_id": str(get("parent_session_id") or "").strip() or None,
        "started_at": get("started_at"),
        "last_activity_at": get("last_activity_at"),
    }


def load_hermes_session(
    session_id: str,
    hermes_home: str | os.PathLike[str] | None = None,
) -> dict[str, Any] | None:
    """Read one session and its active messages from a read-only state.db snapshot."""
    if not isinstance(session_id, str) or not session_id.strip():
        return None
    needle = session_id.strip()
    home = _resolve_home(hermes_home)

    def _load(conn: sqlite3.Connection) -> dict[str, Any] | None:
        cols = _columns(conn, "sessions")
        if "id" not in cols:
            return None
        wanted = [
            c
            for c in (
                "id",
                "source",
                "title",
                "cwd",
                "project_id",
                "archived",
                "hidden",
                "parent_session_id",
                "started_at",
                "last_activity_at",
            )
            if c in cols
        ]
        row = conn.execute(
            f"SELECT {', '.join(wanted)} FROM sessions WHERE id = ?", (needle,)
        ).fetchone()
        if row is None:
            return None
        session = _session_dict(row, cols)
        session["messages"] = _load_messages(conn, needle)
        return session

    return read_sqlite_snapshot(home / "state.db", _load, prefix="hermes-t3-state-ro-")


def _source_is_excluded(source: str) -> bool:
    value = (source or "").strip().lower()
    if value in {"cron", "subagent"}:
        return True
    return value.startswith(("cron:", "cron-", "cron_", "subagent:", "subagent-", "subagent_"))


def _folder_forms(project_folders: Sequence[Any]) -> list[tuple[str, ...]]:
    forms: list[tuple[str, ...]] = []
    for raw in project_folders or ():
        if isinstance(raw, Mapping):
            raw = raw.get("path")
        norm = normalize_strict_abs_path(raw if isinstance(raw, str) else None)
        if not norm:
            continue
        folder_forms = path_forms(norm)
        if folder_forms:
            forms.append(folder_forms)
    return forms


def _cwd_in_forms(cwd: str, folder_forms: Sequence[tuple[str, ...]]) -> bool:
    norm = normalize_strict_abs_path(cwd)
    if not norm:
        return False
    cwd_forms = path_forms(norm)
    for cwd_form in cwd_forms:
        for forms in folder_forms:
            if any(is_within_root(cwd_form, folder_form) for folder_form in forms):
                return True
    return False


def list_project_sessions(
    project_id: str,
    project_folders: Sequence[Any],
    hermes_home: str | os.PathLike[str] | None = None,
) -> list[dict[str, Any]]:
    """List active, non-hidden, non-cron, non-subagent sessions for a project."""
    if not isinstance(project_id, str) or not project_id.strip():
        return []
    pid = project_id.strip()
    home = _resolve_home(hermes_home)
    folders = _folder_forms(project_folders)

    def _load(conn: sqlite3.Connection) -> list[dict[str, Any]]:
        cols = _columns(conn, "sessions")
        if "id" not in cols:
            return []
        wanted = [
            c
            for c in (
                "id",
                "source",
                "title",
                "cwd",
                "project_id",
                "archived",
                "hidden",
                "parent_session_id",
                "started_at",
                "last_activity_at",
            )
            if c in cols
        ]
        rows = conn.execute(f"SELECT {', '.join(wanted)} FROM sessions").fetchall()
        sessions: list[dict[str, Any]] = []
        for row in rows:
            session = _session_dict(row, cols)
            if not session["id"] or session["archived"] or session["hidden"]:
                continue
            if _source_is_excluded(session["source"]):
                continue
            if session["project_id"]:
                if session["project_id"] != pid:
                    continue
            elif not _cwd_in_forms(session["cwd"], folders):
                continue
            sessions.append(session)
        sessions.sort(
            key=lambda item: (
                -_timestamp_sort_value(item.get("last_activity_at")),
                item["id"],
            )
        )
        return sessions

    return read_sqlite_snapshot(home / "state.db", _load, prefix="hermes-t3-state-ro-") or []


def _timestamp_sort_value(value: Any) -> float:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    if isinstance(value, str) and value.strip():
        try:
            return float(value.strip())
        except ValueError:
            try:
                text = value.strip().replace("Z", "+00:00")
                parsed = datetime.fromisoformat(text)
                if parsed.tzinfo is None:
                    parsed = parsed.replace(tzinfo=UTC)
                return parsed.timestamp()
            except ValueError:
                return 0.0
    return 0.0


# ── Host selection ──────────────────────────────────────────────────────────


def _user_home() -> Path:
    return Path.home()


def _same_home(left: Any, right: Path) -> bool:
    if not isinstance(left, str) or not left.strip():
        return False
    try:
        a = os.path.normcase(os.path.realpath(os.path.abspath(os.path.expanduser(left.strip()))))
        b = os.path.normcase(os.path.realpath(os.path.abspath(str(right))))
    except OSError:
        return False
    return a == b


def _path_requires_user_home(path: str) -> bool:
    if not isinstance(path, str) or not path.strip():
        return False
    expanded = os.path.expanduser(path.strip())
    if not os.path.isabs(expanded):
        return False
    current = os.path.normpath(expanded)
    uid = os.getuid() if hasattr(os, "getuid") else -1
    while True:
        try:
            st = os.stat(current)
        except FileNotFoundError:
            pass
        except OSError:
            return False
        else:
            if stat.S_ISDIR(st.st_mode) and st.st_uid == uid and not (stat.S_IMODE(st.st_mode) & stat.S_IXOTH):
                return True
        parent = os.path.dirname(current)
        if parent == current:
            return False
        current = parent


async def _probe_host_config(
    config: T3ProviderConfig,
    token_store: T3ClientTokenStore,
    host: str,
    record: T3TokenRecord,
    url: str,
    client_factory: Any,
) -> dict[str, Any] | None:
    client = _make_client(config, url, record, token_store, client_factory)
    try:
        await client.connect()
        server_config = await client.server_get_config()
    except (T3AuthError, T3ConnectionError, T3RpcError, T3TransportSecurityError):
        return None
    finally:
        with contextlib.suppress(Exception):
            await client.close()
    return dict(server_config) if isinstance(server_config, Mapping) else None


def _environment_id_from_config(server_config: Mapping[str, Any] | None) -> str:
    if not isinstance(server_config, Mapping):
        return ""
    env = server_config.get("environment")
    if isinstance(env, Mapping):
        for key in ("environmentId", "environment_id", "id"):
            value = env.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
    for key in ("environmentId", "environment_id"):
        value = server_config.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def _host_can_access(info: Mapping[str, Any], path: str, user_home: Path) -> bool:
    if not isinstance(path, str) or not path.strip():
        return False
    expanded = os.path.expanduser(path.strip())
    if not os.path.exists(expanded):
        return False
    if _path_requires_user_home(expanded):
        return _same_home(info.get("home_directory"), user_home)
    return True


def _choose_local_host(
    candidates: list[dict[str, Any]],
    paths: Sequence[str],
    local_alias: str,
) -> str | None:
    if not candidates:
        return None
    user_home = _user_home()
    path_list = [p for p in paths if isinstance(p, str) and p.strip()]
    if any(_path_requires_user_home(p) for p in path_list):
        matched = [c for c in candidates if _same_home(c.get("home_directory"), user_home)]
        if matched:
            matched.sort(key=lambda c: (0 if c["alias"] == local_alias else 1, c["alias"]))
            return str(matched[0]["alias"])
    primary = path_list[0] if path_list else None
    best_alias: str | None = None
    best_key: tuple[int, int, int] | None = None
    for info in sorted(candidates, key=lambda c: c["alias"]):
        primary_ok = 1 if primary and _host_can_access(info, primary, user_home) else 0
        folder_count = sum(1 for p in path_list if _host_can_access(info, p, user_home))
        key = (primary_ok, folder_count, 1 if info["alias"] == local_alias else 0)
        if best_key is None or key > best_key:
            best_key = key
            best_alias = str(info["alias"])
    return best_alias


async def select_t3_host(
    config: T3ProviderConfig | Mapping[str, Any] | None,
    *,
    host: str | None = None,
    paths: Sequence[str] = (),
    hermes_home: Path | str | None = None,
    client_factory: Any = None,
) -> str:
    """Select an explicit host or the best reachable local T3 host."""
    cfg = _resolve_config(config)
    home = _resolve_home(hermes_home)
    token_store = T3ClientTokenStore(hermes_home=home)
    if isinstance(host, str) and host.strip():
        alias = host.strip()
        configured = alias in cfg.known_hosts()
        paired = False
        if not configured:
            with contextlib.suppress(Exception):
                paired = token_store.load(alias, check_expiry=False) is not None
        if not configured and not paired:
            raise T3SyncError(f"Unknown T3 host {alias!r}")
        return alias

    local_aliases = [cfg.local_host_alias]
    local_aliases.extend(
        sorted(
            alias
            for alias, host_cfg in cfg.hosts.items()
            if host_cfg.local is True and alias != cfg.local_host_alias
        )
    )
    candidates: list[dict[str, Any]] = []
    for alias in dict.fromkeys(local_aliases):
        url = cfg.url_for_host(alias)
        if not url:
            continue
        try:
            clean = validate_t3_base_url(url)
            record = token_store.load(alias, expected_base_url=clean, check_expiry=True)
        except (T3ConfigError, T3TransportSecurityError, T3TokenStoreError):
            continue
        if record is None:
            continue
        server_config = await _probe_host_config(cfg, token_store, alias, record, clean, client_factory)
        if server_config is None:
            continue
        candidates.append(
            {
                "alias": alias,
                "home_directory": server_config.get("homeDirectory"),
                "environment_id": _environment_id_from_config(server_config) or record.environment_id,
            }
        )
    chosen = _choose_local_host(candidates, paths, cfg.local_host_alias)
    if chosen is None:
        raise T3SyncError("No reachable paired local T3 host is available")
    return chosen


# ── Project descriptors ─────────────────────────────────────────────────────


def _folder_paths(project: Mapping[str, Any]) -> list[str]:
    paths: list[str] = []
    primary = project.get("primary_path")
    if isinstance(primary, str) and primary.strip():
        paths.append(primary)
    for folder in project.get("folders") or []:
        if isinstance(folder, Mapping):
            path = folder.get("path")
            if isinstance(path, str) and path.strip() and path not in paths:
                paths.append(path)
    return paths


def _safe_project_name(name: Any, workspace_root: str) -> str:
    text = name.strip() if isinstance(name, str) else ""
    if text and text.casefold() != "no project":
        return _redact_text(text)
    base = Path(workspace_root).name if workspace_root else ""
    return base or "Session workspace"


def _describe_project(project: Mapping[str, Any]) -> dict[str, Any]:
    folders = project.get("folders") if isinstance(project.get("folders"), list) else []
    workspace_root = ""
    primary = project.get("primary_path")
    if isinstance(primary, str) and primary.strip():
        workspace_root = normalize_abs_path(primary)
    if not workspace_root:
        ordered = sorted(
            (f for f in folders if isinstance(f, Mapping) and isinstance(f.get("path"), str)),
            key=lambda f: (0 if f.get("is_primary") else 1, str(f.get("path"))),
        )
        if ordered:
            workspace_root = normalize_abs_path(str(ordered[0]["path"]))
    if not workspace_root:
        for path in _folder_paths(project):
            workspace_root = normalize_abs_path(path)
            break
    if not workspace_root:
        raise T3SyncError("Project has no usable workspace directory")
    tracked_raw: list[dict[str, str]] = []
    for folder in folders:
        if not isinstance(folder, Mapping):
            continue
        raw_path = folder.get("path")
        if not isinstance(raw_path, str) or not raw_path.strip():
            continue
        label = folder.get("label") if isinstance(folder.get("label"), str) else ""
        entry_path = normalize_abs_path(raw_path)
        name = label.strip() or Path(entry_path).name or entry_path
        tracked_raw.append({"path": entry_path, "name": name})
    tracked = _select_track_folders(tracked_raw, root=workspace_root)
    match_paths = list(dict.fromkeys([workspace_root, *_folder_paths(project)]))
    return {
        "hermes_project_id": str(project.get("id") or ""),
        "slug": str(project.get("slug") or ""),
        "name": _safe_project_name(project.get("name"), workspace_root),
        "workspace_root": workspace_root,
        "tracked_folders": tracked,
        "match_paths": match_paths,
        "folder_paths": _folder_paths(project),
    }


def _synthetic_project(session: Mapping[str, Any]) -> dict[str, Any]:
    cwd = normalize_strict_abs_path(session.get("cwd") if isinstance(session.get("cwd"), str) else None)
    if not cwd:
        raise T3SyncError("Session has no owning project and no working directory")
    base = Path(cwd).name or "Session workspace"
    if base.strip().casefold() == "no project":
        base = "Session workspace"
    return {
        "id": "",
        "slug": "",
        "name": base,
        "primary_path": cwd,
        "folders": [{"path": cwd, "label": base, "is_primary": True}],
    }


def _resolve_session_project(session: Mapping[str, Any], home: Path) -> dict[str, Any]:
    project_id = str(session.get("project_id") or "").strip()
    if project_id:
        found = find_hermes_project(project_id, home)
        if found is not None:
            return found
    cwd = session.get("cwd") if isinstance(session.get("cwd"), str) else ""
    norm_cwd = normalize_strict_abs_path(cwd)
    if norm_cwd:
        cwd_forms = path_forms(norm_cwd)
        best: tuple[int, int, str] | None = None
        best_project: dict[str, Any] | None = None
        for project in list_hermes_projects(home):
            for folder in project.get("folders") or []:
                if not isinstance(folder, Mapping):
                    continue
                norm_folder = normalize_strict_abs_path(folder.get("path"))
                if not norm_folder:
                    continue
                folder_forms = path_forms(norm_folder)
                longest = max(
                    (
                        len(folder_form)
                        for folder_form in folder_forms
                        for cwd_form in cwd_forms
                        if is_within_root(cwd_form, folder_form)
                    ),
                    default=None,
                )
                if longest is None:
                    continue
                rank = (-longest, 0 if folder.get("is_primary") else 1, str(project.get("slug") or ""))
                if best is None or rank < best:
                    best = rank
                    best_project = project
        if best_project is not None:
            return best_project
    return _synthetic_project(session)


def _environment_id(
    record: T3TokenRecord | None,
    server_config: Mapping[str, Any] | None,
    host: str,
) -> str:
    from_config = _environment_id_from_config(server_config)
    if from_config:
        return from_config
    if record is not None and record.environment_id:
        return record.environment_id
    return f"env-{host}"


def _primary_environment_id(token_store: T3ClientTokenStore, local_alias: str) -> str | None:
    try:
        record = token_store.load(local_alias, check_expiry=False)
    except (T3TokenExpiredError, T3TokenPinMismatchError, T3TokenStoreError):
        return None
    if record is not None and record.environment_id:
        return record.environment_id
    return None


def _deep_link(
    cfg: T3ProviderConfig,
    host: str,
    token_store: T3ClientTokenStore,
    environment_id: str,
    target_id: str,
    *,
    kind: str,
) -> str | None:
    builder = build_t3_thread_url if kind == "thread" else build_t3_project_url
    target_web = cfg.web_url_for_host(host)
    if host == cfg.local_host_alias:
        return builder(target_web, environment_id, target_id) if target_web else None
    host_cfg = cfg.hosts.get(host)
    if host_cfg is not None and host_cfg.web_url:
        return builder(host_cfg.web_url, environment_id, target_id)
    primary_env = _primary_environment_id(token_store, cfg.local_host_alias)
    primary_web = cfg.web_url_for_host(cfg.local_host_alias)
    if primary_env and primary_web and primary_env != environment_id:
        return builder(
            primary_web,
            environment_id,
            target_id,
            primary_environment_id=primary_env,
            primary_web_url=primary_web,
        )
    return builder(target_web, environment_id, target_id) if target_web else None


# ── Sync engine ─────────────────────────────────────────────────────────────


async def _find_project_snapshot(client: Any, project_id: str) -> dict[str, Any] | None:
    try:
        projects = await client.projects_list()
    except (T3ConnectionError, T3RpcError):
        return None
    for project in projects:
        if not isinstance(project, Mapping):
            continue
        if project.get("id") == project_id and project.get("deletedAt") is None:
            return dict(project)
    return None


def _session_title(session: Mapping[str, Any], project_name: str, cwd: str) -> str:
    raw = session.get("title") if isinstance(session.get("title"), str) else ""
    title = _redact_text(raw).strip()
    if not title:
        title = Path(cwd).name if cwd else project_name
    if not title or title.casefold() == "no project":
        title = project_name or "Hermes session"
    return title[:160]


def _distinct_worktree(session_cwd: str, workspace_root: str) -> str | None:
    norm_cwd = normalize_strict_abs_path(session_cwd)
    if not norm_cwd:
        return None
    if not workspace_root:
        return norm_cwd
    norm_root = normalize_abs_path(workspace_root)
    if norm_cwd == norm_root:
        return None
    if set(path_forms(norm_cwd)) & set(path_forms(norm_root)):
        return None
    return norm_cwd


def _worktree_rejected(exc: T3RpcCallError) -> bool:
    combined = f"{exc.error_tag or ''} {exc}".lower()
    return exc.error_tag == "ProjectInvalidError" or "worktree" in combined or "invalid path" in combined


async def _create_thread_with_fallback(
    client: Any,
    *,
    project_id: str,
    title: str,
    model_selection: Mapping[str, str],
    runtime_mode: str,
    worktree_path: str | None,
) -> dict[str, Any]:
    try:
        return await client.create_idle_thread(
            project_id=project_id,
            title=title,
            model_selection=model_selection,
            runtime_mode=runtime_mode,
            worktree_path=worktree_path,
        )
    except T3RpcCallError as exc:
        if worktree_path is None or not _worktree_rejected(exc):
            raise
        return await client.create_idle_thread(
            project_id=project_id,
            title=title,
            model_selection=model_selection,
            runtime_mode=runtime_mode,
            worktree_path=None,
        )


async def _existing_active_thread(
    client: Any,
    store: SyncedSessionsStore,
    host: str,
    session_id: str,
    project_id: str,
    force_new: bool,
) -> dict[str, Any] | None:
    if force_new:
        return None
    stored = store.get(host, session_id)
    if stored is None or stored.get("project_id") != project_id:
        return None
    alive = await client.thread_exists_and_active(stored["thread_id"])
    if alive is None:
        return None
    return stored


async def _ensure_session_thread(
    client: Any,
    *,
    cfg: T3ProviderConfig,
    host: str,
    store: SyncedSessionsStore,
    session: Mapping[str, Any],
    project_id: str,
    workspace_root: str,
    environment_id: str,
    project_snapshot: Mapping[str, Any] | None,
    settings: Mapping[str, Any] | None,
    server_config: Mapping[str, Any] | None,
    force_new: bool,
) -> dict[str, Any]:
    session_id = str(session.get("id") or "").strip()
    stored = await _existing_active_thread(client, store, host, session_id, project_id, force_new)
    if stored is not None:
        store.put(
            host,
            session_id,
            project_id=project_id,
            thread_id=stored["thread_id"],
            environment_id=environment_id or stored.get("environment_id", ""),
            cwd=str(session.get("cwd") or ""),
        )
        return {
            "thread_id": stored["thread_id"],
            "reused": True,
            "created": False,
            "title": _session_title(
                session, str(session.get("project_name") or ""), str(session.get("cwd") or "")
            ),
            "model_selection": None,
        }
    selection = select_idle_model_selection(project_snapshot, settings, server_config)
    cwd = str(session.get("cwd") or "")
    title = _session_title(session, str(session.get("project_name") or ""), cwd)
    worktree = _distinct_worktree(cwd, workspace_root)
    created = await _create_thread_with_fallback(
        client,
        project_id=project_id,
        title=title,
        model_selection=selection,
        runtime_mode=cfg.runtime_mode_for_host(host),
        worktree_path=worktree,
    )
    thread_id = str(created.get("threadId") or created.get("thread_id") or "").strip()
    if not thread_id:
        raise T3SyncError("T3 did not return a thread id for the new session thread")
    store.put(
        host,
        session_id,
        project_id=project_id,
        thread_id=thread_id,
        environment_id=environment_id,
        cwd=cwd,
    )
    return {
        "thread_id": thread_id,
        "reused": False,
        "created": True,
        "title": title,
        "model_selection": selection,
    }


def _dry_run_project_result(
    cfg: T3ProviderConfig,
    home: Path,
    host: str | None,
    project: Mapping[str, Any],
    desc: Mapping[str, Any],
    with_sessions: bool,
) -> dict[str, Any]:
    alias = (host or cfg.local_host_alias).strip()
    sessions = list_project_sessions(project["id"], desc["folder_paths"], home) if with_sessions else []
    return {
        "ok": True,
        "dry_run": True,
        "host": alias,
        "hermes_project_id": project.get("id"),
        "project_id": None,
        "slug": project.get("slug"),
        "name": desc["name"],
        "title": desc["name"],
        "workspace_root": desc["workspace_root"],
        "created": None,
        "tracked_folders_added": [],
        "skipped_folders": [],
        "with_sessions": with_sessions,
        "sessions": [{"session_id": s["id"], "title": s["title"], "cwd": s["cwd"]} for s in sessions],
    }


async def _sync_project_on_host(
    cfg: T3ProviderConfig,
    home: Path,
    chosen: str,
    project: Mapping[str, Any],
    desc: Mapping[str, Any],
    store: SyncedSessionsStore,
    *,
    with_sessions: bool,
    client_factory: Any,
) -> dict[str, Any]:
    token_store = T3ClientTokenStore(hermes_home=home)
    record, url = _load_host_record(cfg, token_store, chosen)
    client = _make_client(cfg, url, record, token_store, client_factory)
    try:
        await client.connect()
        ensured = await client.ensure_project_detailed(
            desc["workspace_root"],
            title=desc["name"],
            tracked_folders=desc["tracked_folders"],
            match_paths=desc["match_paths"],
        )
        server_config = await client.server_get_config()
        env_id = _environment_id(record, server_config, chosen)
        project_id = ensured["project_id"]
        link = _deep_link(cfg, chosen, token_store, env_id, project_id, kind="project")
        results: list[dict[str, Any]] = []
        if with_sessions:
            results = await _sync_project_sessions(
                client,
                cfg=cfg,
                home=home,
                host=chosen,
                project=project,
                desc=desc,
                store=store,
                project_id=project_id,
                workspace_root=ensured["workspace_root"],
                environment_id=env_id,
                server_config=server_config,
            )
        return {
            "ok": True,
            "host": chosen,
            "environment_id": env_id,
            "hermes_project_id": project.get("id"),
            "project_id": project_id,
            "slug": project.get("slug"),
            "name": desc["name"],
            "title": ensured["title"],
            "created": ensured["created"],
            "workspace_root": ensured["workspace_root"],
            "tracked_folders_added": ensured["tracked_folders_added"],
            "skipped_folders": ensured["skipped_folders"],
            "url": link,
            "with_sessions": with_sessions,
            "sessions": results,
        }
    finally:
        with contextlib.suppress(Exception):
            await client.close()


async def _sync_project_sessions(
    client: Any,
    *,
    cfg: T3ProviderConfig,
    home: Path,
    host: str,
    project: Mapping[str, Any],
    desc: Mapping[str, Any],
    store: SyncedSessionsStore,
    project_id: str,
    workspace_root: str,
    environment_id: str,
    server_config: Mapping[str, Any],
) -> list[dict[str, Any]]:
    sessions = list_project_sessions(str(project.get("id") or ""), desc["folder_paths"], home)
    if not sessions:
        return []
    settings = await client.server_get_settings()
    snapshot = await _find_project_snapshot(client, project_id)
    token_store = T3ClientTokenStore(hermes_home=home)
    results: list[dict[str, Any]] = []
    for session in sessions:
        enriched = dict(session)
        enriched["project_name"] = desc["name"]
        try:
            outcome = await _ensure_session_thread(
                client,
                cfg=cfg,
                host=host,
                store=store,
                session=enriched,
                project_id=project_id,
                workspace_root=workspace_root,
                environment_id=environment_id,
                project_snapshot=snapshot,
                settings=settings,
                server_config=server_config,
                force_new=False,
            )
        except (T3AuthError, T3ConnectionError, T3TransportSecurityError):
            raise
        except (T3RpcError, T3SyncError, ValueError) as exc:
            results.append({"session_id": session["id"], "ok": False, "error": type(exc).__name__})
            continue
        link = _deep_link(cfg, host, token_store, environment_id, outcome["thread_id"], kind="thread")
        results.append(
            {
                "session_id": session["id"],
                "ok": True,
                "thread_id": outcome["thread_id"],
                "title": outcome["title"],
                "reused": outcome["reused"],
                "url": link,
            }
        )
    return results


async def sync_project_to_t3(
    selector: str,
    *,
    host: str | None = None,
    with_sessions: bool = False,
    dry_run: bool = False,
    config: T3ProviderConfig | Mapping[str, Any] | None = None,
    hermes_home: Path | str | None = None,
    client_factory: Any = None,
) -> dict[str, Any]:
    """Sync one Hermes project and its folders to a T3 host."""
    cfg = _resolve_config(config)
    home = _resolve_home(hermes_home)
    project = find_hermes_project(selector, home)
    if project is None:
        raise T3ProjectNotFoundError(f"Hermes project {selector!r} not found")
    desc = _describe_project(project)
    if dry_run:
        return _dry_run_project_result(cfg, home, host, project, desc, with_sessions)
    paths = [desc["workspace_root"], *desc["folder_paths"]]
    chosen = await select_t3_host(
        cfg, host=host, paths=paths, hermes_home=home, client_factory=client_factory
    )
    store = SyncedSessionsStore(hermes_home=home)
    return await _sync_project_on_host(
        cfg,
        home,
        chosen,
        project,
        desc,
        store,
        with_sessions=with_sessions,
        client_factory=client_factory,
    )


async def sync_all_projects_to_t3(
    *,
    host: str | None = None,
    with_sessions: bool = False,
    dry_run: bool = False,
    config: T3ProviderConfig | Mapping[str, Any] | None = None,
    hermes_home: Path | str | None = None,
    client_factory: Any = None,
) -> dict[str, Any]:
    """Sync every active Hermes project to T3, collecting per-project errors."""
    cfg = _resolve_config(config)
    home = _resolve_home(hermes_home)
    projects = list_hermes_projects(home)
    results: list[dict[str, Any]] = []
    failed = 0
    for project in projects:
        pid = project["id"]
        try:
            result = await sync_project_to_t3(
                pid,
                host=host,
                with_sessions=with_sessions,
                dry_run=dry_run,
                config=cfg,
                hermes_home=home,
                client_factory=client_factory,
            )
        except (T3AuthError, T3ConnectionError, T3TransportSecurityError):
            raise
        except (T3RpcError, T3SyncError, T3ConfigError, ValueError) as exc:
            failed += 1
            results.append(
                {
                    "ok": False,
                    "hermes_project_id": pid,
                    "slug": project.get("slug"),
                    "error": type(exc).__name__,
                }
            )
            continue
        results.append(result)
    return {
        "ok": failed == 0,
        "dry_run": dry_run,
        "host": host,
        "total": len(projects),
        "synced": len(projects) - failed,
        "failed": failed,
        "projects": results,
    }


async def open_session_in_t3(
    session_id: str,
    *,
    host: str | None = None,
    force_new: bool = False,
    seed_history: bool = False,
    config: T3ProviderConfig | Mapping[str, Any] | None = None,
    hermes_home: Path | str | None = None,
    client_factory: Any = None,
) -> dict[str, Any]:
    """Open a Hermes session as a visible idle T3 thread and return its deep link."""
    if not isinstance(session_id, str) or not session_id.strip():
        raise T3SessionNotFoundError("session_id must be a non-empty string")
    cfg = _resolve_config(config)
    home = _resolve_home(hermes_home)
    session = load_hermes_session(session_id.strip(), home)
    if session is None:
        raise T3SessionNotFoundError(f"Hermes session {session_id!r} not found")
    project = _resolve_session_project(session, home)
    desc = _describe_project(project)
    paths = [
        p
        for p in [session.get("cwd"), desc["workspace_root"], *desc["folder_paths"]]
        if isinstance(p, str) and p.strip()
    ]
    chosen = await select_t3_host(
        cfg, host=host, paths=paths, hermes_home=home, client_factory=client_factory
    )
    token_store = T3ClientTokenStore(hermes_home=home)
    record, url = _load_host_record(cfg, token_store, chosen)
    store = SyncedSessionsStore(hermes_home=home)
    client = _make_client(cfg, url, record, token_store, client_factory)
    try:
        await client.connect()
        ensured = await client.ensure_project_detailed(
            desc["workspace_root"],
            title=desc["name"],
            tracked_folders=desc["tracked_folders"],
            match_paths=desc["match_paths"],
        )
        project_id = ensured["project_id"]
        workspace_root = ensured["workspace_root"]
        server_config = await client.server_get_config()
        env_id = _environment_id(record, server_config, chosen)
        enriched = dict(session)
        enriched["project_name"] = desc["name"]
        stored = await _existing_active_thread(
            client, store, chosen, session["id"], project_id, force_new
        )
        if stored is not None:
            outcome = await _ensure_session_thread(
                client,
                cfg=cfg,
                host=chosen,
                store=store,
                session=enriched,
                project_id=project_id,
                workspace_root=workspace_root,
                environment_id=env_id,
                project_snapshot=None,
                settings=None,
                server_config=server_config,
                force_new=force_new,
            )
        else:
            settings = await client.server_get_settings()
            snapshot = await _find_project_snapshot(client, project_id)
            outcome = await _ensure_session_thread(
                client,
                cfg=cfg,
                host=chosen,
                store=store,
                session=enriched,
                project_id=project_id,
                workspace_root=workspace_root,
                environment_id=env_id,
                project_snapshot=snapshot,
                settings=settings,
                server_config=server_config,
                force_new=True,
            )
        link = _deep_link(cfg, chosen, token_store, env_id, outcome["thread_id"], kind="thread")
        result: dict[str, Any] = {
            "ok": True,
            "host": chosen,
            "environment_id": env_id,
            "session_id": session["id"],
            "project_id": project_id,
            "hermes_project_id": desc["hermes_project_id"] or None,
            "thread_id": outcome["thread_id"],
            "title": outcome["title"],
            "cwd": session.get("cwd") or "",
            "workspace_root": workspace_root,
            "reused": outcome["reused"],
            "created": outcome["created"],
            "url": link,
        }
        if seed_history:
            result["handoff_prompt"] = build_t3_handoff_context(
                session.get("messages") or [],
                session_id=session["id"],
                title=session.get("title") or None,
                cwd=session.get("cwd") or None,
                project_name=desc["name"],
                project_folders=desc["folder_paths"],
            )
        return result
    finally:
        with contextlib.suppress(Exception):
            await client.close()


async def list_t3_hosts(
    *,
    config: T3ProviderConfig | Mapping[str, Any] | None = None,
    hermes_home: Path | str | None = None,
    client_factory: Any = None,
) -> list[dict[str, Any]]:
    """Return safe T3 host metadata without tokens, pairing codes or URL userinfo."""
    cfg = _resolve_config(config)
    home = _resolve_home(hermes_home)
    token_store = T3ClientTokenStore(hermes_home=home)
    aliases: list[str] = list(cfg.known_hosts())
    try:
        for entry in sorted(token_store.tokens_dir.glob("*.json")):
            if entry.is_file() and not entry.is_symlink():
                stem = entry.stem
                if stem and stem not in aliases:
                    aliases.append(stem)
    except OSError:
        pass
    hosts: list[dict[str, Any]] = []
    for alias in aliases:
        url = cfg.url_for_host(alias)
        web_url = cfg.web_url_for_host(alias)
        record: T3TokenRecord | None = None
        store_error: str | None = None
        try:
            record = token_store.load(alias, check_expiry=False)
        except T3TokenStoreError as exc:
            store_error = type(exc).__name__
        info: dict[str, Any] = {
            "alias": alias,
            "url": _scrub_url(url),
            "web_url": _scrub_url(web_url),
            "web_url_explicit": cfg.has_explicit_web_url(alias),
            "local": cfg.is_host_local(alias),
            "paired": record is not None,
            "environment_id": record.environment_id if record is not None else None,
            "reachable": False,
        }
        if store_error:
            info["error"] = store_error
        elif record is not None and url:
            try:
                clean = validate_t3_base_url(url)
                server_config = await _probe_host_config(
                    cfg, token_store, alias, record, clean, client_factory
                )
                info["reachable"] = server_config is not None
                if server_config is not None and not info["environment_id"]:
                    info["environment_id"] = _environment_id_from_config(server_config) or None
            except (T3ConfigError, T3TransportSecurityError):
                info["reachable"] = False
        hosts.append(info)
    return hosts
