"""Unified provider-credential lifecycle across every store Hermes reads.

Deleting a key from ``.env`` alone leaves the stale ``credential_pool`` entry (and the
``provider_models_cache.json`` row) behind, so the provider keeps appearing in the model picker
even across restarts (the pool loader is additive-only). Every surface that saves or removes a
provider credential should route through :func:`save_provider_env_credential` /
:func:`remove_provider_env_credential` so all stores stay consistent.
"""

from __future__ import annotations

import hashlib
import threading
from typing import Any, Callable, Dict, List

__all__ = [
    "purge_env_credential_references",
    "remove_provider_env_credential",
    "save_delegated_env_credential",
    "save_provider_env_credential",
]


def _providers_for_env_var(env_var: str) -> list[str]:
    """Provider ids whose registered api_key_env_vars include ``env_var``."""
    try:
        from hermes_cli.auth_plugin_providers import canonical_registry_rows
        rows = canonical_registry_rows()
    except Exception:
        return []
    hits: list[str] = []
    for pid, cfg in rows:
        try:
            if env_var in (cfg.api_key_env_vars or ()):
                hits.append(pid)
        except Exception:
            continue
    return hits


def _for_each_provider(providers: list[str], import_path: str, *args: Any) -> None:
    """Best-effort ``module.fn(provider, *args)`` for every provider; failures never propagate."""
    try:
        import importlib

        module_name, fn_name = import_path.rsplit(".", 1)
        fn = getattr(importlib.import_module(module_name), fn_name)
        for provider in providers:
            fn(provider, *args)
    except Exception:
        pass


def _prune_env_pool_entries(env_var: str) -> list[str]:
    """Drop ``credential_pool`` entries seeded from ``env:<env_var>``; return providers pruned.

    Spans ALL providers (shared vars like GITHUB_TOKEN seed several). Entries with any other
    source (OAuth, device-code, manual, borrowed-CLI) are preserved verbatim.
    """
    from hermes_cli.auth import _auth_store_lock, _load_auth_store, _save_auth_store

    source = f"env:{env_var}"
    pruned: list[str] = []
    with _auth_store_lock():
        auth_store = _load_auth_store()
        pool = auth_store.get("credential_pool")
        if not isinstance(pool, dict):
            return pruned
        for provider in list(pool.keys()):
            entries = pool[provider]
            if not isinstance(entries, list):
                continue
            kept = [e for e in entries if not (isinstance(e, dict) and e.get("source") == source)]
            if len(kept) == len(entries):
                continue
            pruned.append(provider)
            if kept:
                pool[provider] = kept
            else:
                del pool[provider]
        if pruned:
            _save_auth_store(auth_store)
    return pruned


def _scrub_config_yaml_mirrors(old_value: str, new_value: str | None) -> list[str]:
    """Reconcile config.yaml api_key mirrors holding ``old_value``; return dotted paths touched.

    Value-matched on purpose: only an entry holding the SAME credential that just changed in
    ``.env`` is touched. ``new_value=None`` removes the field. Operates on the RAW user config
    so defaults are never baked into the user's file.
    """
    from hermes_cli.config_backend import config_exists
    if not old_value:
        return []
    from hermes_cli.config import atomic_config_replace, get_config_path, read_user_config_raw, user_config_edit

    config_path = get_config_path()
    if not config_exists(config_path):
        return []
    try:
        user_config = read_user_config_raw(config_path)
    except Exception:
        return []
    if not user_config or not _replace_api_key_mirrors(user_config, old_value, new_value):
        return []
    # Another process may be saving a different setting: redo the edit on a read made under the lock.
    with user_config_edit(config_path) as user_config:
        touched = _replace_api_key_mirrors(user_config, old_value, new_value)
        if touched:
            atomic_config_replace(config_path, user_config)
    return touched


def _replace_api_key_mirrors(user_config: dict, old_value: str, new_value: str | None) -> list[str]:
    """Edit ``user_config`` in place; return the dotted paths that held ``old_value``."""
    touched: list[str] = []

    def _fix(section: Any, key_path: str, fields: tuple[str, ...] = ("api_key", "api")) -> None:
        # "api" is the legacy alias for model.api_key in older configs. In the keyed ``providers``
        # schema ``api`` means the base_url, not a credential, so that section passes
        # ``fields=("api_key",)``.
        if not isinstance(section, dict):
            return
        for field in fields:
            current = section.get(field)
            if isinstance(current, str) and current == old_value:
                if new_value:
                    section[field] = new_value
                else:
                    section.pop(field, None)
                touched.append(f"{key_path}.{field}")

    def _items(value: Any, allow_list: bool):
        if isinstance(value, dict):
            return value.items()
        return enumerate(value) if allow_list and isinstance(value, list) else ()

    _fix(user_config.get("model"), "model")
    for task, slot_cfg in _items(user_config.get("auxiliary"), False):
        _fix(slot_cfg, f"auxiliary.{task}")
    for name, entry in _items(user_config.get("custom_providers"), True):
        _fix(entry, f"custom_providers.{name}")

    # ``providers.<id>.api_key`` (v12+) is where dashboard/desktop write custom-endpoint
    # credentials. It is a real inline secret with higher precedence than the env var, so a stale
    # copy shadows a rotation (persistent 401 with a key the UI no longer shows) and survives a
    # removal that promised to clear EVERY store.
    for provider_id, entry in _items(user_config.get("providers"), False):
        _fix(entry, f"providers.{provider_id}", fields=("api_key",))
    return touched


def purge_env_credential_references(
    env_var: str, *, clear_models_cache: bool = True) -> dict[str, Any]:
    """Remove non-.env references to an env-var credential.

    Prunes env-seeded pool entries and (optionally) the affected ``provider_models_cache.json`` rows
    so the model picker stops advertising a provider whose key is gone.

    See #59761.
    """
    pruned = _prune_env_pool_entries(env_var)
    providers = sorted(set(pruned) | set(_providers_for_env_var(env_var)))
    # Make the removal sticky the same way `hermes auth remove` does: a lingering shell export (or
    # another live process's os.environ) would otherwise re-seed the pool entry on the next
    # load_pool(). The save path lifts the suppression on an explicit re-add.
    _for_each_provider(providers, "hermes_cli.auth.suppress_credential_source", f"env:{env_var}")
    if clear_models_cache and providers:
        # Best-effort — a cache failure must not block the credential removal itself.
        _for_each_provider(providers, "hermes_cli.models.clear_provider_models_cache")
    return {"pool_pruned": pruned, "providers": providers}


def save_provider_env_credential(env_var: str, value: str) -> dict[str, Any]:
    """Save/update a credential in ``.env`` and reconcile every mirror.

    config.yaml mirrors of the PREVIOUS value are updated so a stale higher-precedence copy cannot
    shadow the rotation, and ``load_pool()`` runs now so the env-seeded ``credential_pool`` entry
    lands in ``auth.json`` (a ``.env``-only write left env-backed providers 401'ing).

    Suppressed ``env:<VAR>`` pool sources are re-enabled so a deliberate re-add through the UI behaves like
    ``hermes auth add``. See #62269.
    The save also forces an immediate ``load_pool()`` for every provider registered against this env var so
    the env-seeded ``credential_pool`` entry is materialized to ``auth.json`` right now — the live runtime
    reads from the pool, and before #96058 the Desktop "Save" action only touched ``.env`` while
    ``auth.json``'s mtime stayed unchanged, so an OpenCode Go (or any other env-backed provider) request
    kept 401'ing until the user ran ``hermes auth add <provider> --type api-key`` separately. This makes the
    Desktop save's effect on disk match what ``hermes auth add`` does.
    """
    from hermes_cli.config import load_env, require_env_writable, save_env_value

    # A blank save would clobber a working key and the mirror scrub below would copy the blank into
    # config.yaml; removal has its own path (remove_provider_env_credential / DELETE /api/env).
    if not value.strip():
        raise ValueError(f"Refusing to save an empty value for {env_var}; remove the key instead.")
    # A locked key must fail here: save_env_value's refusal returns like a success, and the mirror
    # scrub below would still move the new value into config.yaml.
    require_env_writable(env_var, "set")
    old_value = load_env().get(env_var)
    save_env_value(env_var, value)

    config_updates: list[str] = []
    if value and old_value and old_value != value:
        config_updates = _scrub_config_yaml_mirrors(old_value, value)

    # A prior removal may have suppressed this env source; a fresh save is an explicit re-add.
    providers = _providers_for_env_var(env_var)
    _for_each_provider(providers, "hermes_cli.auth.unsuppress_credential_source", f"env:{env_var}")

    # ``load_pool`` is idempotent and additive-only for env sources, so re-running is safe even when
    # the pool already had this entry. Best-effort: never masks the successful .env write above.
    _for_each_provider(providers, "agent.credential_pool.load_pool")

    return {"ok": True, "key": env_var, "config_updates": config_updates}


def save_delegated_env_credential(
    env_var: str,
    value: str,
    *,
    commit_lock,
    admitted: Callable[[], bool],
    confirm_overwrite: bool,
    shown_fingerprint: str | None,
    mark_committed: Callable[[], None],
) -> dict[str, Any]:
    """Delegated ``.env`` save. Admission and the shown fingerprint share the write.

    Lock order is ``commit_lock`` then ``_env_write_lock``. ``admitted`` and
    ``mark_committed`` must not acquire either lock. Cancellation takes only
    ``commit_lock``. ``committed`` is set only after the file write returns.
    The returned dict never includes a secret value.
    """
    from agent.redact import register_vault_redaction_value  # health: allow PLC0415 -- redact imports config
    from agent.secret_scope import load_env_file  # health: allow PLC0415 -- loaded with config
    from hermes_cli.config import (  # health: allow PLC0415 -- config imports this module
        _env_line_defines_key,
        _env_write_lock,
        _publish_env_value,
        _quote_env_value,
        _read_env_lines,
        _write_env_lines,
        ensure_hermes_home,
        env_write_refusal,
        get_env_path,
        invalidate_env_cache,
        normalize_env_value_for_write,
        validate_env_var_name_for_write,
    )

    if not isinstance(commit_lock, type(threading.Lock())):
        return {"ok": False, "reason": "cancelled"}
    if env_write_refusal(env_var, "set"):
        return {"ok": False, "reason": "key_locked"}
    validate_env_var_name_for_write(env_var)
    value = normalize_env_value_for_write(env_var, value)
    ensure_hermes_home()
    env_path = get_env_path()
    previous = None
    with commit_lock:
        with _env_write_lock(env_path):
            if not admitted():
                return {"ok": False, "reason": "cancelled"}
            if env_write_refusal(env_var, "set"):
                return {"ok": False, "reason": "key_locked"}
            existing = load_env_file(env_path, for_overwrite_check=True).get(env_var) or ""
            if not admitted():
                return {"ok": False, "reason": "cancelled"}
            if existing and not _shown_fingerprint_matches(
                existing, confirm_overwrite, shown_fingerprint,
            ):
                return {"ok": False, "reason": "overwrite_unconfirmed"}
            if not admitted():
                return {"ok": False, "reason": "cancelled"}
            previous = existing or None

            def _persist_isolation() -> None:
                from terminal_backends.env_passthrough import (  # health: allow PLC0415 -- env_passthrough import cycle
                    record_delegated_env_capture,
                )
                try:
                    record_delegated_env_capture(env_var)
                except Exception as exc:
                    raise _IsolationNotPersisted from exc

            try:
                replaced = _replace_env_key_locked(
                    env_path, env_var, value, _read_env_lines, _quote_env_value,
                    _env_line_defines_key, _write_env_lines,
                    admitted=admitted, before_replace=_persist_isolation,
                )
            except _IsolationNotPersisted:
                return {"ok": False, "reason": "cancelled"}
            if not replaced:
                return {"ok": False, "reason": "cancelled"}
        mark_committed()
    _publish_env_value(env_var, value)
    invalidate_env_cache()
    if value and isinstance(previous, str) and previous and previous != value:
        _scrub_config_yaml_mirrors(previous, value)
    providers = _providers_for_env_var(env_var)
    _for_each_provider(providers, "hermes_cli.auth.unsuppress_credential_source", f"env:{env_var}")
    _for_each_provider(providers, "agent.credential_pool.load_pool")
    register_vault_redaction_value(value)
    return {"ok": True}


def _shown_fingerprint_matches(existing, confirm_overwrite, shown_fingerprint) -> bool:
    if confirm_overwrite is not True:
        return False
    if not isinstance(shown_fingerprint, str) or len(shown_fingerprint) != 12:
        return False
    digest = hashlib.sha256(existing.encode("utf-8")).hexdigest()[:12]
    return digest == shown_fingerprint


class _IsolationNotPersisted(Exception):
    """The isolation marker could not be written. ``.env`` must not change."""


def _binding_is_target(binding_key, key, defines) -> bool:
    """True when the dotenv parser's key is the assignment being replaced."""
    if not isinstance(binding_key, str) or not binding_key:
        return False
    if binding_key == key:
        return True
    return bool(defines(f"{binding_key}=", key))


def _bindings_with_replacement(env_path, key, new_binding, defines) -> list[str]:
    """Parser bindings with every ``key`` assignment replaced by one single-line binding.

    Unrelated bindings are copied from ``binding.original.string``, so a quoted
    value that merely contains the name is left byte-for-byte. Duplicate and
    multiline target bindings are dropped. A new key is appended.
    """
    import io

    from dotenv.parser import parse_stream

    raw = env_path.read_bytes().removeprefix(b"\xef\xbb\xbf")
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        text = raw.decode("latin-1")
    parts: list[str] = []
    placed = False
    for binding in parse_stream(io.StringIO(text)):
        if _binding_is_target(binding.key, key, defines):
            if not placed:
                parts.append(new_binding)
                placed = True
            continue
        parts.append(binding.original.string)
    if not placed:
        if parts and not parts[-1].endswith(("\n", "\r")):
            parts.append("\n")
        parts.append(new_binding)
    return parts


def _replace_env_key_locked(
    env_path, key, value, read_lines, quote, defines, write_lines, *,
    admitted=None, before_replace=None,
) -> bool:
    """Caller holds ``_env_write_lock``. False means admission refused the replace.

    ``read_lines`` still runs so a reread hook can refuse admission before the
    replace. The bytes written are parser bindings, not physical lines.
    """
    if env_path.exists():
        read_lines(env_path)
    new_binding = f"{key}={quote(value)}\n"
    lines = (
        _bindings_with_replacement(env_path, key, new_binding, defines)
        if env_path.exists() else [new_binding]
    )
    return write_lines(
        env_path, lines, preserve_mode=env_path.exists(), newline="",
        admitted=admitted, before_replace=before_replace,
    )


def remove_provider_env_credential(env_var: str) -> dict[str, Any]:
    """Remove a credential from EVERY store: ``.env`` (and process env), env-seeded
    ``credential_pool`` entries, model-cache rows, config.yaml mirrors of the same value."""
    from hermes_cli.config import load_env, remove_env_value, require_env_writable

    # Before the pool prune and mirror scrub: a refused remove must not strip the other stores.
    require_env_writable(env_var, "remove")
    old_value = load_env().get(env_var)
    removed_from_env = remove_env_value(env_var)
    refs = purge_env_credential_references(env_var)
    config_scrubbed = _scrub_config_yaml_mirrors(old_value, None) if old_value else []

    return {
        "ok": True,
        "key": env_var,
        "removed": removed_from_env,
        "pool_pruned": refs["pool_pruned"],
        "providers": refs["providers"],
        "config_scrubbed": config_scrubbed,
        "found": bool(removed_from_env or refs["pool_pruned"] or config_scrubbed)}
