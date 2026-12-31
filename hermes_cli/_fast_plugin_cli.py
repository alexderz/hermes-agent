"""Manifest-backed fast dispatch for standalone plugin CLI commands.

Runs right after ``main._apply_profile_override()`` — before ``main.py`` imports
config, logging, provider flows, the ~40-subcommand argparse tree, or all
installed plugins. Keeps helper, watcher, and cron invocations well inside
tight systemd memory limits.

Only bundled plugins that explicitly declare ``fast_cli: <module>:<callable>``
in ``plugin.yaml`` (and are not shadowed by a user or project override) qualify.
Every safety invariant is preserved:

- ``HERMES_DISABLE_FAST_PLUGIN_CLI=1`` disables the fast path cleanly.
- Leading global flags (``--safe-mode``, ``--ignore-user-config``, ``--help``,
  unknown flags) fall straight back to full CLI dispatch.
- ``HERMES_SAFE_MODE`` / ``HERMES_IGNORE_USER_CONFIG`` fall back to full CLI
  dispatch.
- Container routing (``container_exec_info()``) wins before host dispatch.
- Active-profile ``plugins.enabled`` / ``plugins.disabled`` (plus managed
  scope when present; unreadable managed scope fails closed) are enforced
  strictly: disabled or non-enabled plugins fall back to full dispatch so
  disablement is never bypassed.
"""

from __future__ import annotations

import importlib
import os
import re
import stat
import sys
from pathlib import Path
from typing import Callable, Optional

_PLUGIN_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]*$")
_MODULE_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*$")
_ATTR_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_TRUTHY = frozenset({"1", "true", "yes", "on"})
_CLI_ENTRY_NAMES = frozenset({"hermes", "hermes-agent", "hermes.exe", "hermes-agent.exe"})


def _env_truthy(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in _TRUTHY


def _project_root() -> Path:
    from hermes_cli import _startup_fast

    return Path(_startup_fast.project_root_str())


def _bundled_plugins_dir() -> Path:
    override = os.environ.get("HERMES_BUNDLED_PLUGINS", "").strip()
    if override:
        return Path(override)
    return _project_root() / "plugins"


def _active_home() -> Optional[Path]:
    raw = os.environ.get("HERMES_HOME", "").strip()
    if raw:
        return Path(raw)
    try:
        from hermes_constants import get_default_hermes_root

        return Path(get_default_hermes_root())
    except Exception:  # health: allow BLE001 -- unreadable default home falls back to full dispatch
        return None


def _has_manifest(plugin_dir: Path) -> bool:
    return any((plugin_dir / name).exists() for name in ("plugin.yaml", "plugin.yml", "plugin.json"))


def _is_shadowed(command_name: str, hermes_home: Path) -> bool:
    """True when a user or opt-in project plugin shadows the bundled directory.

    Shadowed plugins fall back to full dispatch so impostor checks and catalog
    removal checks always run.
    """
    if _has_manifest(hermes_home / "plugins" / command_name):
        return True
    if _env_truthy("HERMES_ENABLE_PROJECT_PLUGINS"):
        try:
            cwd = Path.cwd()
        except OSError:
            return True
        if _has_manifest(cwd / ".hermes" / "plugins" / command_name):
            return True
    return False


def _parse_scalar_manifest(path: Path) -> Optional[dict[str, str]]:
    """Read simple top-level ``key: value`` scalars from ``plugin.yaml`` without PyYAML/ruamel.

    Returns ``None`` on I/O errors or if the file cannot be read cleanly.
    """
    try:
        text = path.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeDecodeError):
        return None
    fields: dict[str, str] = {}
    for raw_line in text.splitlines():
        if not raw_line or raw_line[0].isspace():
            continue
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#") or ":" not in stripped:
            continue
        key, _, rest = stripped.partition(":")
        key = key.strip()
        if key not in {"name", "kind", "fast_cli"}:
            continue
        value = rest.split(" #", 1)[0].strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in {"'", '"'}:
            value = value[1:-1]
        if not value or value[0] in {"[", "{", "|", ">", "&", "*", "!"}:
            return None
        fields[key] = value
    return fields


def _read_fast_manifest(plugin_dir: Path, command_name: str) -> Optional[dict[str, str]]:
    manifest_file = next(
        (plugin_dir / name for name in ("plugin.yaml", "plugin.yml") if (plugin_dir / name).is_file()),
        None,
    )
    if manifest_file is None:
        return None
    fields = _parse_scalar_manifest(manifest_file)
    if not fields:
        return None
    spec = fields.get("fast_cli", "").strip()
    if not spec or ":" not in spec:
        return None
    module_name, sep, attr_name = spec.partition(":")
    if not sep or ":" in attr_name:
        return None
    if not (_MODULE_RE.fullmatch(module_name) and _ATTR_RE.fullmatch(attr_name)):
        return None
    rel_py = Path(*module_name.split(".")).with_suffix(".py")
    if not (plugin_dir / rel_py).is_file():
        return None
    return {
        "name": fields.get("name", command_name).strip() or command_name,
        "kind": fields.get("kind", "standalone").strip() or "standalone",
        "module": module_name,
        "attr": attr_name,
    }


def _managed_config_state() -> str:
    """Return ``"present"``, ``"absent"``, or ``"unreadable"`` for the IT managed-scope overlay.

    Uses ``os.stat()`` directly because ``Path.is_file()`` silently turns
    ``PermissionError`` (e.g. a ``chmod 000`` managed directory) into ``False``.
    """
    override = os.environ.get("HERMES_MANAGED_DIR", "").strip()
    if override:
        managed_dir = Path(override)
    elif os.name != "nt":
        managed_dir = Path("/etc/hermes")
    else:
        return "absent"
    try:
        os.stat(managed_dir)
    except (FileNotFoundError, NotADirectoryError):
        return "absent"
    except OSError:
        return "unreadable"
    try:
        st = os.stat(managed_dir / "config.yaml")  # config-reader: ok — IT managed-scope overlay, not user config.yaml
    except (FileNotFoundError, NotADirectoryError):
        return "absent"
    except OSError:
        return "unreadable"
    return "present" if stat.S_ISREG(st.st_mode) else "absent"


def _plugin_policy_allows(command_name: str, manifest_name: str, hermes_home: Path) -> bool:
    """Honor ``plugins.enabled`` / ``plugins.disabled`` identically to ``gate_manifest``.

    Fail closed (return False) on missing, unreadable, or non-mapping config so
    the full CLI path handles diagnostics and never bypasses disablement.
    """
    managed_state = _managed_config_state()
    if managed_state == "unreadable":
        return False
    try:
        if managed_state == "present":
            from hermes_cli.config import load_config_readonly

            config = load_config_readonly()
        else:
            from hermes_cli.config_backend import config_exists, read_config_doc

            cfg_path = hermes_home / "config.yaml"
            if not config_exists(cfg_path):
                return False
            config = read_config_doc(cfg_path)
    except Exception:  # health: allow BLE001 -- config errors fail closed to full dispatch
        return False
    if not isinstance(config, dict):
        return False
    plugins = config.get("plugins")
    if not isinstance(plugins, dict):
        return False
    raw_disabled = plugins.get("disabled")
    disabled = {item for item in raw_disabled if isinstance(item, str)} if isinstance(raw_disabled, list) else set()
    raw_enabled = plugins.get("enabled")
    if not isinstance(raw_enabled, list):
        return False
    enabled = {item for item in raw_enabled if isinstance(item, str)}
    names = {command_name, manifest_name}
    if names & disabled:
        return False
    return bool(names & enabled)


def _fast_config_reader() -> dict:
    """Read the current context's config without importing ``hermes_cli.config``."""
    managed_state = _managed_config_state()
    if managed_state == "unreadable":
        return {}
    if managed_state == "present":
        from hermes_cli.config import load_config_readonly

        data = load_config_readonly()
        return data if isinstance(data, dict) else {}
    from hermes_cli.config_backend import config_exists, read_config_doc
    from hermes_constants import get_hermes_home

    cfg_path = Path(get_hermes_home()) / "config.yaml"
    if not config_exists(cfg_path):
        return {}
    data = read_config_doc(cfg_path)
    return data if isinstance(data, dict) else {}


def _bind_fast_config_reader(command_name: str):
    """Temporarily provide ``_fast_config_reader`` if the plugin exposes that slot."""
    try:
        profiles_mod = importlib.import_module(f"plugins.{command_name}.profiles")
    except ModuleNotFoundError:
        return None
    if not hasattr(profiles_mod, "_fast_config_reader"):
        return None
    previous = profiles_mod._fast_config_reader
    profiles_mod._fast_config_reader = _fast_config_reader
    return (profiles_mod, previous)


def _load_entrypoint(command_name: str, module_name: str, attr_name: str) -> Optional[Callable]:
    target = f"plugins.{command_name}.{module_name}"
    mod = importlib.import_module(target)
    fn = getattr(mod, attr_name, None)
    return fn if callable(fn) else None


def _advertise_agent_env() -> None:
    os.environ.setdefault("AI_AGENT", "hermes-agent")
    os.environ.setdefault("HERMES_AGENT", "true")


def _invoke_with_reader(command_name: str, fn: Callable, args: list[str]) -> int:
    _advertise_agent_env()
    binding = _bind_fast_config_reader(command_name)
    try:
        rc = fn(args)
    finally:
        if binding is not None:
            binding[0]._fast_config_reader = binding[1]
    if rc is None:
        return 0
    return rc if isinstance(rc, int) and not isinstance(rc, bool) else 1


def try_fast_plugin_cli(
    argv: list[str] | None = None,
    *,
    skip_container_check: bool = False,
) -> Optional[int]:
    """Dispatch a manifest-declared bundled plugin CLI without full startup.

    Returns the integer exit code when handled, or ``None`` to fall back to
    normal full CLI dispatch.
    """
    if _env_truthy("HERMES_DISABLE_FAST_PLUGIN_CLI"):
        return None
    if argv is None:
        argv = sys.argv[1:]
    if not argv:
        return None
    command_name = argv[0]
    if not command_name or command_name.startswith("-") or not _PLUGIN_NAME_RE.fullmatch(command_name):
        return None
    if _env_truthy("HERMES_SAFE_MODE") or _env_truthy("HERMES_IGNORE_USER_CONFIG"):
        return None

    plugin_dir = _bundled_plugins_dir() / command_name
    manifest = _read_fast_manifest(plugin_dir, command_name)
    if manifest is None or manifest["kind"] != "standalone":
        return None

    # Honor explicit HERMES_BUNDLED_PLUGINS overrides only when the module is importable under plugins/.
    if os.environ.get("HERMES_BUNDLED_PLUGINS", "").strip():
        default_dir = _project_root() / "plugins" / command_name
        try:
            if plugin_dir.resolve() != default_dir.resolve():
                return None
        except OSError:
            return None

    hermes_home = _active_home()
    if hermes_home is None or _is_shadowed(command_name, hermes_home):
        return None

    # Container routing is top-level policy and must win before host dispatch.
    if not skip_container_check:
        from hermes_cli import _startup_fast

        if _startup_fast.container_mode_may_be_active():
            try:
                from hermes_cli.main_container import container_exec_info

                if container_exec_info():
                    return None
            except Exception:  # health: allow BLE001 -- container probe errors fall back to full dispatch
                return None

    if not _plugin_policy_allows(command_name, manifest["name"], hermes_home):
        return None

    fn = _load_entrypoint(command_name, manifest["module"], manifest["attr"])
    if fn is None:
        return None

    return _invoke_with_reader(command_name, fn, list(argv[1:]))


def is_cli_entrypoint(module_name: str) -> bool:
    """True only when ``hermes_cli.main`` runs as the CLI entrypoint, not a library import."""
    if os.environ.get("PYTEST_CURRENT_TEST"):
        return False
    if module_name == "__main__":
        return True
    argv0 = sys.argv[0] if sys.argv else ""
    if os.path.basename(argv0).lower() in _CLI_ENTRY_NAMES:
        return True
    return argv0 == "-c" and bool(getattr(sys, "_hermes_pin_default_home", False))


def exit_if_handled(argv: list[str], module_name: str = "__main__") -> None:
    """Module-level fast hook for ``hermes_cli/main.py``: exit at once when handled."""
    if argv and not argv[0].startswith("-") and is_cli_entrypoint(module_name):
        rc = try_fast_plugin_cli(argv)
        if rc is not None:
            raise SystemExit(rc)


def run_in_main(argv: list[str]) -> bool:
    """In-``main()`` fast hook (after container routing); returns True when handled."""
    rc = try_fast_plugin_cli(argv, skip_container_check=True)
    if rc is None:
        return False
    if rc != 0:
        raise SystemExit(rc)
    return True
