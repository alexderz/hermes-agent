"""CLI subcommands for the bundled T3 Code provider plugin (``hermes t3 ...``).

Provides:
- ``hermes t3 pair [--url URL] [--label LABEL] [--host HOST]``
- ``hermes t3 status [--json]``
- ``hermes t3 tools-token {create,update,revoke,list}``

Security invariants:
- Pairing codes and tokens are NEVER accepted via CLI argv.
- Pairing codes are read from stdin (when non-tty) or masked ``getpass`` prompt (when tty).
- Tokens, tickets, and pairing codes are never logged.
"""

from __future__ import annotations

import argparse
import asyncio
import concurrent.futures
import contextlib
import getpass
import json
import math
import re
import sys
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from agent.transports.hermes_tools_http import (
    HTTP_EXPOSED_TOOLS,
    SESSION_TOOL_ORDER,
    create_host_token,
    list_host_tokens,
    revoke_host_token,
    update_host_token,
)
from hermes_cli.config import load_config
from hermes_constants import get_hermes_home

try:
    from .config import (
        T3ClientTokenStore,
        T3ConfigError,
        T3ProviderConfig,
        T3TokenExpiredError,
        T3TokenPinMismatchError,
        T3TokenRecord,
        T3TokenStoreError,
        load_t3_provider_config,
    )
    from .project_sync import is_local_t3_target
    from .workspace_sync import (
        T3ProjectNotFoundError,
        T3SessionNotFoundError,
        T3SyncError,
        open_session_in_t3,
        sync_all_projects_to_t3,
        sync_project_to_t3,
    )
    from .rpc_client import (
        T3AuthError,
        T3ConnectionError,
        T3RpcClient,
        T3RpcError,
        T3TransportSecurityError,
        exchange_pairing_code,
        validate_t3_base_url,
    )
except ImportError:  # pragma: no cover - direct / standalone import
    from config import (  # type: ignore[no-redef]
        T3ClientTokenStore,
        T3ConfigError,
        T3ProviderConfig,
        T3TokenExpiredError,
        T3TokenPinMismatchError,
        T3TokenRecord,
        T3TokenStoreError,
        load_t3_provider_config,
    )
    from project_sync import is_local_t3_target  # type: ignore[no-redef]
    from workspace_sync import (  # type: ignore[no-redef]
        T3ProjectNotFoundError,
        T3SessionNotFoundError,
        T3SyncError,
        open_session_in_t3,
        sync_all_projects_to_t3,
        sync_project_to_t3,
    )
    from rpc_client import (  # type: ignore[no-redef]
        T3AuthError,
        T3ConnectionError,
        T3RpcClient,
        T3RpcError,
        T3TransportSecurityError,
        exchange_pairing_code,
        validate_t3_base_url,
    )

__all__ = [
    "DEFAULT_TOOLS_TOKEN_FILENAME",
    "default_tools_token_store_path",
    "handle_t3_command",
    "setup_t3_parser",
]

DEFAULT_TOOLS_TOKEN_FILENAME = "hermes-tools-tokens.json"


def _run_async(coro: Any) -> Any:
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)
    with concurrent.futures.ThreadPoolExecutor(max_workers=1, thread_name_prefix="t3-cli") as pool:
        return pool.submit(asyncio.run, coro).result()


def _load_raw_config() -> dict[str, Any]:
    try:
        cfg = load_config()
        return dict(cfg) if isinstance(cfg, Mapping) else {}
    except Exception:
        return {}


def default_tools_token_store_path(
    raw_config: Mapping[str, Any] | None = None,
    *,
    hermes_home: Path | str | None = None,
) -> Path:
    """Resolve the ``hermes-tools-tokens.json`` path from config or ``<HERMES_HOME>/plugin-data/t3-provider/``."""
    cfg = raw_config if raw_config is not None else _load_raw_config()
    http_sec = cfg.get("hermes_tools_http") if isinstance(cfg, Mapping) else None
    if isinstance(http_sec, Mapping):
        configured = http_sec.get("token_store_path")
        if isinstance(configured, str) and configured.strip():
            return Path(configured.strip()).expanduser()
    base = Path(hermes_home) if hermes_home is not None else Path(get_hermes_home())
    return base / "plugin-data" / "t3-provider" / DEFAULT_TOOLS_TOKEN_FILENAME


def _read_pairing_code() -> str:
    """Read a T3 one-time pairing code from stdin (non-tty) or masked getpass prompt (tty)."""
    if not sys.stdin.isatty():
        return sys.stdin.read().strip()
    return getpass.getpass("Enter T3 one-time pairing code: ").strip()


def _extract_hidden_tags(settings: Mapping[str, Any]) -> list[str]:
    raw = settings.get("hiddenThreadTags")
    if isinstance(raw, list):
        return [str(t) for t in raw if isinstance(t, str)]
    return []


def _extract_hermes_instances(settings: Mapping[str, Any]) -> list[str]:
    """Extract discovered ``*-hermes`` provider instance IDs from T3 ``server.getSettings``."""
    found: set[str] = set()

    def _walk_providers(obj: Any) -> None:
        if isinstance(obj, Mapping):
            for k, v in obj.items():
                if isinstance(k, str) and k.endswith("-hermes"):
                    found.add(k)
                if isinstance(v, Mapping):
                    iid = v.get("instanceId") or v.get("id")
                    if isinstance(iid, str) and iid.endswith("-hermes"):
                        found.add(iid)
                    _walk_providers(v)
                elif isinstance(v, list):
                    _walk_providers(v)
        elif isinstance(obj, list):
            for item in obj:
                if isinstance(item, str) and item.endswith("-hermes"):
                    found.add(item)
                elif isinstance(item, Mapping):
                    iid = item.get("instanceId") or item.get("id")
                    if isinstance(iid, str) and iid.endswith("-hermes"):
                        found.add(iid)

    for key in ("providers", "providerInstances", "instances"):
        if key in settings:
            _walk_providers(settings[key])
    return sorted(found)


def _extract_environment_id(token_payload: Mapping[str, Any], settings: Mapping[str, Any], host: str) -> str:
    for container in (token_payload, settings):
        for key in ("environment_id", "environmentId"):
            val = container.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
    server_obj = settings.get("server")
    if isinstance(server_obj, Mapping):
        for key in ("environmentId", "environment_id", "id"):
            val = server_obj.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
    return f"env-{host}"


def _slugify_label(label: str) -> str:
    return re.sub(r"[^a-z0-9-]+", "-", label.strip().lower()).strip("-")[:64]


def _scrub_url_userinfo(url: str) -> str:
    """Strip embedded username/password userinfo from a URL before printing or returning it."""
    raw = url.strip()
    if not raw:
        return raw
    try:
        parts = urlsplit(raw)
    except ValueError:
        return raw
    if not parts.scheme or "@" not in parts.netloc:
        return raw
    host = parts.hostname or ""
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    try:
        port = parts.port
    except ValueError:
        port = None
    netloc = f"{host}:{port}" if port is not None else host
    return urlunsplit((parts.scheme, netloc, parts.path, parts.query, parts.fragment))


def _scrub_peer_url_entries(raw_urls: Any) -> list[Any]:
    if not isinstance(raw_urls, list):
        return []
    scrubbed: list[Any] = []
    for entry in raw_urls:
        if isinstance(entry, str):
            scrubbed.append(_scrub_url_userinfo(entry))
        elif isinstance(entry, Mapping):
            item = dict(entry)
            for key in ("url", "baseUrl", "href"):
                if isinstance(item.get(key), str):
                    item[key] = _scrub_url_userinfo(item[key])
            scrubbed.append(item)
        else:
            scrubbed.append(entry)
    return scrubbed


async def _cmd_pair_async(
    *,
    url: str,
    host: str,
    label: str,
    code: str,
    config: T3ProviderConfig,
    token_store: T3ClientTokenStore,
    client_factory: Any = None,
) -> dict[str, Any]:
    clean_url = validate_t3_base_url(url)
    token_payload = await exchange_pairing_code(
        clean_url,
        code,
        client_label=label,
        timeout_s=config.connect_timeout_s,
    )
    if not isinstance(token_payload, Mapping):
        raise T3AuthError("Pairing response from T3 server was not a JSON object.")
    raw_access_token = token_payload.get("access_token")
    if not isinstance(raw_access_token, str) or not raw_access_token.strip():
        raise T3AuthError("Pairing response from T3 server is missing a valid 'access_token'.")
    access_token = raw_access_token.strip()

    raw_expires_at = token_payload.get("expires_at")
    if raw_expires_at is None or raw_expires_at == "":
        expires_at = time.time() + 30 * 86400
    else:
        if isinstance(raw_expires_at, bool):
            raise T3AuthError("Pairing response from T3 server contained an invalid 'expires_at' value.")
        try:
            expires_at = float(raw_expires_at)
        except (TypeError, ValueError) as exc:
            raise T3AuthError(
                "Pairing response from T3 server contained an invalid 'expires_at' value."
            ) from exc
        if not math.isfinite(expires_at) or expires_at <= 0:
            raise T3AuthError("Pairing response from T3 server contained an invalid 'expires_at' value.")

    settings: dict[str, Any] = {}
    factory = client_factory or T3RpcClient
    client = factory(
        clean_url,
        access_token=access_token,
        connect_timeout_s=config.connect_timeout_s,
        reconnect_max_attempts=1,
        token_store=token_store,
    )
    try:
        await client.connect()
        settings = await client.server_get_settings()
    finally:
        with contextlib.suppress(Exception):
            await client.close()

    environment_id = _extract_environment_id(token_payload, settings, host)
    record = T3TokenRecord(
        access_token=access_token,
        expires_at=expires_at,
        environment_id=environment_id,
        base_url=clean_url,
    )
    saved_path = token_store.save(host, record)
    hidden_tags = _extract_hidden_tags(settings)
    managed_tag = config.hidden_tag
    return {
        "host": host,
        "url": clean_url,
        "environment_id": environment_id,
        "token_path": str(saved_path),
        "ws_verified": True,
        "hidden_tags": hidden_tags,
        "managed_tag": managed_tag,
        "managed_tag_hidden": managed_tag in hidden_tags,
    }


def _cmd_pair(args: argparse.Namespace) -> int:
    raw_cfg = _load_raw_config()
    try:
        config = load_t3_provider_config(raw_cfg)
    except T3ConfigError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    host = (getattr(args, "host", None) or config.local_host_alias).strip()
    url = (getattr(args, "url", None) or config.url_for_host(host) or config.primary_url).strip()
    label = (getattr(args, "label", None) or "hermes").strip() or "hermes"

    try:
        clean_url = validate_t3_base_url(url)
    except T3TransportSecurityError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    code = _read_pairing_code()
    if not code:
        print("Error: pairing code is empty.", file=sys.stderr)
        return 1

    token_store = T3ClientTokenStore(hermes_home=get_hermes_home())
    try:
        info = _run_async(
            _cmd_pair_async(
                url=clean_url,
                host=host,
                label=label,
                code=code,
                config=config,
                token_store=token_store,
            )
        )
    except (T3AuthError, T3TransportSecurityError, T3ConnectionError, T3RpcError, T3TokenStoreError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    finally:
        # Drop local reference to pairing code.
        code = ""

    print(
        f"Paired T3 host '{info['host']}' ({info['url']}, env={info['environment_id']}). "
        f"WebSocket verified; token saved to {info['token_path']} (0600)."
    )
    if not info["managed_tag_hidden"]:
        print(
            f"Warning: T3 hiddenThreadTags does not include '{info['managed_tag']}'. "
            "Add it in T3 server settings so Hermes-managed threads stay out of the main sidebar.",
            file=sys.stderr,
        )
    return 0


async def _collect_status_async(
    config: T3ProviderConfig,
    token_store: T3ClientTokenStore,
    client_factory: Any = None,
) -> dict[str, Any]:
    local_alias = config.local_host_alias
    primary_url = config.url_for_host(local_alias) or config.primary_url
    status: dict[str, Any] = {
        "primary": {
            "host": local_alias,
            "url": _scrub_url_userinfo(primary_url),
            "reachable": False,
            "paired": False,
            "error": None,
            "hidden_thread_tags": [],
            "managed_tag": config.hidden_tag,
            "managed_tag_hidden": False,
        },
        "configured_instance_map": dict(config.instance_map),
        "discovered_hermes_instances": [],
        "peers": [],
    }

    try:
        clean_url = validate_t3_base_url(primary_url)
    except T3TransportSecurityError as exc:
        status["primary"]["error"] = str(exc)
        return status

    try:
        record = token_store.load(local_alias, expected_base_url=clean_url, check_expiry=True)
    except (T3TokenExpiredError, T3TokenPinMismatchError, T3TokenStoreError) as exc:
        status["primary"]["error"] = str(exc)
        return status

    if record is None:
        status["primary"]["error"] = "Not paired. Run `hermes t3 pair`."
        return status

    status["primary"]["paired"] = True
    status["primary"]["environment_id"] = record.environment_id

    factory = client_factory or T3RpcClient
    client = factory(
        clean_url,
        access_token=record.access_token,
        connect_timeout_s=config.connect_timeout_s,
        reconnect_max_attempts=1,
        token_store=token_store,
    )
    try:
        await client.connect()
        settings = await client.server_get_settings()
        hidden_tags = _extract_hidden_tags(settings)
        status["primary"]["reachable"] = True
        status["primary"]["hidden_thread_tags"] = hidden_tags
        status["primary"]["managed_tag_hidden"] = config.hidden_tag in hidden_tags
        status["discovered_hermes_instances"] = _extract_hermes_instances(settings)

        try:
            links = await client.peer_links_list()
        except Exception as exc:
            status["peers_error"] = str(exc)
            links = []

        for lnk in links:
            env_id = str(lnk.get("environmentId") or "").strip()
            label = str(lnk.get("label") or "").strip()
            alias = _slugify_label(label) if label else env_id
            peer_urls = _scrub_peer_url_entries(lnk.get("urls"))
            peer_token_cached = False
            if alias:
                with contextlib.suppress(Exception):
                    peer_token_cached = token_store.load(alias, check_expiry=True) is not None
            status["peers"].append(
                {
                    "alias": alias,
                    "label": label or env_id,
                    "environment_id": env_id,
                    "status": lnk.get("status") or "unknown",
                    "urls": peer_urls,
                    "token_cached": peer_token_cached,
                }
            )
    except (T3AuthError, T3ConnectionError, T3RpcError, T3TransportSecurityError) as exc:
        status["primary"]["error"] = str(exc)
    finally:
        with contextlib.suppress(Exception):
            await client.close()

    return status


def _cmd_status(args: argparse.Namespace) -> int:
    raw_cfg = _load_raw_config()
    try:
        config = load_t3_provider_config(raw_cfg)
    except T3ConfigError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    token_store = T3ClientTokenStore(hermes_home=get_hermes_home())
    info = _run_async(_collect_status_async(config, token_store))

    if getattr(args, "json", False):
        print(json.dumps(info, indent=2, sort_keys=True))
        return 0 if info["primary"]["reachable"] else 1

    prim = info["primary"]
    state = "reachable" if prim["reachable"] else "unreachable"
    print(f"Primary T3 ({prim['host']}): {state} — {prim['url']}")
    if prim.get("error"):
        print(f"  Error: {prim['error']}")
    else:
        tags_str = ", ".join(prim["hidden_thread_tags"]) or "(none)"
        tag_note = "ok" if prim["managed_tag_hidden"] else f"WARNING: missing '{prim['managed_tag']}'"
        print(f"  hiddenThreadTags: {tags_str} ({tag_note})")

    discovered = info["discovered_hermes_instances"]
    configured = info["configured_instance_map"]
    print(f"  Discovered *-hermes instances: {', '.join(discovered) if discovered else '(none)'}")
    if configured:
        pairs = ", ".join(f"{k}->{v}" for k, v in sorted(configured.items()))
        print(f"  Configured instance_map: {pairs}")

    peers = info["peers"]
    if peers:
        print(f"  Peers ({len(peers)}):")
        for p in peers:
            tok_state = "cached" if p["token_cached"] else "not-cached"
            print(
                f"    - {p['alias']} (env={p['environment_id']}, status={p['status']}, token={tok_state})"
            )
    elif info.get("peers_error"):
        print(f"  Peers: error ({info['peers_error']})")
    else:
        print("  Peers: (none)")
    return 0 if prim["reachable"] else 1


def _resolve_tools_store_path(args: argparse.Namespace) -> Path:
    override = getattr(args, "store", None)
    if isinstance(override, str) and override.strip():
        return Path(override.strip()).expanduser()
    return default_tools_token_store_path()


def _host_is_local_t3_target(host_id: str) -> bool:
    """Live locality for the tools-token CLI. A loopback URL alone is not local."""
    try:
        cfg = load_t3_provider_config(_load_raw_config())
        hosts = getattr(cfg, "hosts", None) or {}
        host_cfg = hosts.get(host_id) if isinstance(hosts, Mapping) else None
        explicit_local = bool(host_cfg is not None and host_cfg.local is True)
        return bool(
            is_local_t3_target(
                host_alias=host_id,
                local_host_alias=cfg.local_host_alias,
                base_url=cfg.url_for_host(host_id),
                explicit_local=explicit_local,
            )
        )
    except Exception:
        return False


def _parse_session_tools(raw: str | None) -> list[str] | None:
    """Return canonical session-tool names, or None when the flag was omitted."""
    if raw is None:
        return None
    names = [part.strip() for part in str(raw).split(",") if part.strip()]
    if not names:
        raise ValueError("session tools must be a non-empty subset of the session tools")
    unknown = [name for name in names if name not in SESSION_TOOL_ORDER]
    if unknown:
        raise ValueError(
            "session tools must be a non-empty subset of the session tools, "
            f"got {unknown[0]!r}"
        )
    chosen = set(names)
    return [name for name in SESSION_TOOL_ORDER if name in chosen]


def _refuse_stdio_host(host_id: str) -> bool:
    if host_id == "stdio":
        print("Error: host id 'stdio' is reserved", file=sys.stderr)
        return True
    return False


def _cmd_tools_token_create(args: argparse.Namespace) -> int:
    if _refuse_stdio_host(args.host_id):
        return 1
    store_path = _resolve_tools_store_path(args)
    allowed_tools: list[str] | None = None
    raw_tools = getattr(args, "tools", None)
    if isinstance(raw_tools, str) and raw_tools.strip():
        allowed_tools = [t.strip() for t in raw_tools.split(",") if t.strip()]
    allow_session_leases = bool(getattr(args, "allow_session_leases", False))
    try:
        session_tools = _parse_session_tools(getattr(args, "session_tools", None))
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    if allow_session_leases and not _host_is_local_t3_target(args.host_id):
        print("Error: session leases require a local host", file=sys.stderr)
        return 1
    if allow_session_leases and session_tools is None:
        session_tools = list(SESSION_TOOL_ORDER)
    try:
        result = create_host_token(
            store_path,
            args.host_id,
            allowed_tools=allowed_tools,
            force=bool(getattr(args, "force", False)),
            allow_session_leases=allow_session_leases,
            session_allowed_tools=session_tools,
        )
    except Exception as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    # Plaintext token ONLY on stdout (pipeable into 0600 file install); setup hint on stderr.
    print(result["token"])
    action = "Rotated" if result.get("replaced") else "Created"
    print(
        f"{action} hermes-tools token for host '{result['host_id']}' "
        f"(allowed_tools={','.join(result['allowed_tools'])}; store={store_path}). "
        "This plaintext token is shown once — install it into a 0600 file owned by the T3 user.",
        file=sys.stderr,
    )
    return 0


def _cmd_tools_token_update(args: argparse.Namespace) -> int:
    if _refuse_stdio_host(args.host_id):
        return 1
    store_path = _resolve_tools_store_path(args)
    allow_session_leases = getattr(args, "allow_session_leases", None)
    try:
        session_tools = _parse_session_tools(getattr(args, "session_tools", None))
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    if allow_session_leases is True and not _host_is_local_t3_target(args.host_id):
        print("Error: session leases require a local host", file=sys.stderr)
        return 1
    # An omitted tool list on an opted-in update must be the full canonical set.
    # The store keeps an existing empty list when the argument is left unset.
    if allow_session_leases is True and session_tools is None:
        session_tools = list(SESSION_TOOL_ORDER)
    update_kwargs: dict[str, Any] = {}
    if allow_session_leases is not None:
        update_kwargs["allow_session_leases"] = allow_session_leases
    if session_tools is not None:
        update_kwargs["session_allowed_tools"] = session_tools
    try:
        result = update_host_token(store_path, args.host_id, **update_kwargs)
    except Exception as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    print(
        f"Updated hermes-tools session lease settings for host '{result['host_id']}' "
        f"(allow_session_leases={result['allow_session_leases']})."
    )
    return 0


def _cmd_tools_token_revoke(args: argparse.Namespace) -> int:
    store_path = _resolve_tools_store_path(args)
    try:
        result = revoke_host_token(store_path, args.host_id)
    except Exception as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    print(
        f"Revoked hermes-tools token for host '{result['host_id']}' at {result['revoked_at']}."
    )
    return 0


def _cmd_tools_token_list(args: argparse.Namespace) -> int:
    store_path = _resolve_tools_store_path(args)
    try:
        entries = list_host_tokens(store_path)
    except Exception as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    if getattr(args, "json", False):
        print(json.dumps(entries, indent=2, sort_keys=True))
        return 0
    if not entries:
        print(f"No hermes-tools host tokens found in {store_path}.")
        return 0
    for entry in entries:
        state = "revoked" if entry["revoked"] else "active"
        tools_str = ",".join(entry.get("allowed_tools") or [])
        session_tools = ",".join(entry.get("session_allowed_tools") or [])
        print(
            f"{entry['host_id']}\t{state}\tcreated={entry.get('created_at') or '-'}\t"
            f"revoked={str(bool(entry.get('revoked'))).lower()}\t"
            f"allowed_tools={tools_str}\t"
            f"local={str(bool(entry.get('local'))).lower()}\t"
            f"allow_session_leases={str(bool(entry.get('allow_session_leases'))).lower()}\t"
            f"session_allowed_tools={session_tools}"
        )
    return 0


def _cmd_sync_project(args: argparse.Namespace) -> int:
    raw_cfg = _load_raw_config()
    try:
        config = load_t3_provider_config(raw_cfg)
    except T3ConfigError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    selector = (getattr(args, "selector", None) or "").strip()
    use_all = bool(getattr(args, "all", False))
    if use_all and selector:
        print("Error: pass either a project selector or --all, not both.", file=sys.stderr)
        return 1
    if not use_all and not selector:
        print("Error: pass a project id/slug or --all.", file=sys.stderr)
        return 1
    host = getattr(args, "host", None)
    with_sessions = bool(getattr(args, "with_sessions", False))
    dry_run = bool(getattr(args, "dry_run", False))
    try:
        if use_all:
            info = _run_async(
                sync_all_projects_to_t3(
                    host=host,
                    with_sessions=with_sessions,
                    dry_run=dry_run,
                    config=config,
                    hermes_home=get_hermes_home(),
                )
            )
        else:
            info = _run_async(
                sync_project_to_t3(
                    selector,
                    host=host,
                    with_sessions=with_sessions,
                    dry_run=dry_run,
                    config=config,
                    hermes_home=get_hermes_home(),
                )
            )
    except (
        T3AuthError,
        T3ConnectionError,
        T3RpcError,
        T3TransportSecurityError,
        T3TokenStoreError,
        T3ProjectNotFoundError,
        T3SessionNotFoundError,
        T3SyncError,
    ) as exc:
        print(f"Error: {_scrub_url_userinfo(str(exc))}", file=sys.stderr)
        return 1
    if getattr(args, "json", False):
        print(json.dumps(info, indent=2, sort_keys=True, default=str))
        return 0 if info.get("ok", True) else 1
    if use_all:
        print(
            f"Synced {info.get('synced', 0)}/{info.get('total', 0)} projects "
            f"(failed={info.get('failed', 0)}, dry_run={str(bool(info.get('dry_run'))).lower()})."
        )
        for item in info.get("projects", []):
            if not item.get("ok"):
                err = item.get("error") or "error"
                print(f"  - {item.get('slug') or item.get('hermes_project_id')}: FAILED ({err})")
                continue
            print(
                f"  - {item.get('slug')} -> {item.get('host')} project={item.get('project_id')} "
                f"created={str(bool(item.get('created'))).lower()} "
                f"added={len(item.get('tracked_folders_added') or [])} "
                f"skipped={len(item.get('skipped_folders') or [])}"
            )
        return 0 if info.get("ok", True) else 1
    print(
        f"Synced project '{info.get('slug')}' to {info.get('host')}: "
        f"t3_project_id={info.get('project_id')} created={str(bool(info.get('created'))).lower()} "
        f"workspace_root={info.get('workspace_root')} "
        f"added_folders={len(info.get('tracked_folders_added') or [])} "
        f"skipped_folders={len(info.get('skipped_folders') or [])}"
    )
    if info.get("url"):
        print(f"  URL: {_scrub_url_userinfo(str(info['url']))}")
    for item in info.get("sessions") or []:
        if item.get("ok") is False:
            print(f"  session {item.get('session_id')}: FAILED ({item.get('error')})")
        else:
            print(f"  session {item.get('session_id')} -> thread {item.get('thread_id')}")
    return 0


def _cmd_open_session(args: argparse.Namespace) -> int:
    raw_cfg = _load_raw_config()
    try:
        config = load_t3_provider_config(raw_cfg)
    except T3ConfigError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    try:
        info = _run_async(
            open_session_in_t3(
                args.session_id,
                host=getattr(args, "host", None),
                force_new=bool(getattr(args, "force_new", False)),
                seed_history=bool(getattr(args, "seed_history", False)),
                config=config,
                hermes_home=get_hermes_home(),
            )
        )
    except (
        T3AuthError,
        T3ConnectionError,
        T3RpcError,
        T3TransportSecurityError,
        T3TokenStoreError,
        T3ProjectNotFoundError,
        T3SessionNotFoundError,
        T3SyncError,
    ) as exc:
        print(f"Error: {_scrub_url_userinfo(str(exc))}", file=sys.stderr)
        return 1
    if getattr(args, "json", False):
        print(json.dumps(info, indent=2, sort_keys=True, default=str))
        return 0
    print(
        f"Opened session {info.get('session_id')} in T3 host '{info.get('host')}' "
        f"(thread={info.get('thread_id')}, reused={str(bool(info.get('reused'))).lower()})."
    )
    if info.get("url"):
        print(f"  URL: {_scrub_url_userinfo(str(info['url']))}")
    if info.get("handoff_prompt"):
        print(f"  Handoff prompt ready ({len(str(info['handoff_prompt']))} chars).")
    return 0


def setup_t3_parser(parser: argparse.ArgumentParser) -> None:
    """Attach ``pair``, ``status``, and ``tools-token`` subcommands to the ``hermes t3`` parser."""
    sub = parser.add_subparsers(dest="t3_command", metavar="COMMAND")

    pair_p = sub.add_parser(
        "pair",
        help="Pair Hermes with a T3 Code server (reads one-time code from stdin or masked prompt)",
    )
    pair_p.add_argument("--url", default=None, help="T3 server base URL (default: t3_provider.primary_url)")
    pair_p.add_argument("--label", default="hermes", help="Client label sent to T3 during pairing")
    pair_p.add_argument("--host", default=None, help="Host alias under which to store the paired token")
    pair_p.set_defaults(t3_handler=_cmd_pair)

    status_p = sub.add_parser(
        "status",
        help="Check T3 primary reachability, hiddenThreadTags, *-hermes instances, and peer links",
    )
    status_p.add_argument("--json", action="store_true", help="Output status as JSON")
    status_p.set_defaults(t3_handler=_cmd_status)

    tt_p = sub.add_parser(
        "tools-token",
        help="Manage per-host Bearer tokens for the authenticated hermes-tools HTTP server",
    )
    tt_sub = tt_p.add_subparsers(dest="tools_token_command", metavar="ACTION")

    tt_create = tt_sub.add_parser(
        "create",
        help="Mint (or rotate with --force) a per-host Bearer token and print plaintext once",
    )
    tt_create.add_argument("host_id", help="Host identifier (lowercase [a-z0-9][a-z0-9._-]{0,63})")
    tt_create.add_argument("--force", action="store_true", help="Atomically rotate an existing active token")
    tt_create.add_argument(
        "--tools",
        default=None,
        help=f"Comma-separated allowed tool subset (default: {','.join(sorted(HTTP_EXPOSED_TOOLS))})",
    )
    tt_create.add_argument("--store", default=None, help="Override path to hermes-tools-tokens.json")
    tt_create.add_argument(
        "--allow-session-leases",
        action="store_true",
        help="Opt this local host into session leases",
    )
    tt_create.add_argument(
        "--session-tools",
        default=None,
        help="Comma-separated session tool subset (default: every session tool when leases are enabled)",
    )
    tt_create.set_defaults(t3_handler=_cmd_tools_token_create)

    tt_update = tt_sub.add_parser(
        "update",
        help="Update session-lease settings for an active host token without rotating it",
    )
    tt_update.add_argument("host_id", help="Host identifier to update")
    lease_flags = tt_update.add_mutually_exclusive_group()
    lease_flags.add_argument(
        "--allow-session-leases",
        dest="allow_session_leases",
        action="store_const",
        const=True,
        default=None,
        help="Opt this local host into session leases",
    )
    lease_flags.add_argument(
        "--no-allow-session-leases",
        dest="allow_session_leases",
        action="store_const",
        const=False,
        help="Clear session leases for this host",
    )
    tt_update.add_argument(
        "--session-tools",
        default=None,
        help="Comma-separated session tool subset (default: every session tool when enabling leases)",
    )
    tt_update.add_argument("--store", default=None, help="Override path to hermes-tools-tokens.json")
    tt_update.set_defaults(t3_handler=_cmd_tools_token_update)

    tt_revoke = tt_sub.add_parser(
        "revoke",
        help="Revoke a host's hermes-tools Bearer token immediately",
    )
    tt_revoke.add_argument("host_id", help="Host identifier to revoke")
    tt_revoke.add_argument("--store", default=None, help="Override path to hermes-tools-tokens.json")
    tt_revoke.set_defaults(t3_handler=_cmd_tools_token_revoke)

    tt_list = tt_sub.add_parser(
        "list",
        help="List hermes-tools host token metadata (never prints hashes or plaintext tokens)",
    )
    tt_list.add_argument("--json", action="store_true", help="Output token metadata as JSON")
    tt_list.add_argument("--store", default=None, help="Override path to hermes-tools-tokens.json")
    tt_list.set_defaults(t3_handler=_cmd_tools_token_list)

    sync_p = sub.add_parser(
        "sync-project",
        help="Sync a Hermes project (or all projects) to T3 Code",
    )
    sync_p.add_argument("selector", nargs="?", default=None, help="Hermes project id or slug")
    sync_p.add_argument("--all", action="store_true", help="Sync every active Hermes project")
    sync_p.add_argument("--host", default=None, help="T3 host alias")
    sync_p.add_argument("--with-sessions", action="store_true", help="Also open sessions as idle threads")
    sync_p.add_argument("--dry-run", action="store_true", help="Report the plan without calling T3")
    sync_p.add_argument("--json", action="store_true", help="Output JSON")
    sync_p.set_defaults(t3_handler=_cmd_sync_project)

    open_p = sub.add_parser(
        "open-session",
        help="Open a Hermes session as a visible idle T3 thread",
    )
    open_p.add_argument("session_id", help="Hermes session id")
    open_p.add_argument("--host", default=None, help="T3 host alias")
    open_p.add_argument("--new", action="store_true", dest="force_new", help="Create a fresh thread")
    open_p.add_argument(
        "--seed-history",
        action="store_true",
        dest="seed_history",
        help="Build a redacted handoff prompt from prior Hermes turns",
    )
    open_p.add_argument("--json", action="store_true", help="Output JSON")
    open_p.set_defaults(t3_handler=_cmd_open_session)

    parser.set_defaults(_t3_parser=parser, _tt_parser=tt_p)


def handle_t3_command(args: argparse.Namespace) -> int:
    """Dispatch ``hermes t3 ...`` invocations."""
    handler: Any = getattr(args, "t3_handler", None)
    if callable(handler):
        rc = handler(args)
        return int(rc) if isinstance(rc, int) else 0
    if getattr(args, "t3_command", None) == "tools-token":
        tt_parser = getattr(args, "_tt_parser", None)
        if tt_parser is not None:
            tt_parser.print_help()
        return 2
    t3_parser = getattr(args, "_t3_parser", None)
    if t3_parser is not None:
        t3_parser.print_help()
    return 2
