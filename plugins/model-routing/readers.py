"""Usage readers. Every read is a read-only quota or billing GET: no model call, no tokens spent.

Claude, ChatGPT/Codex and OpenRouter go through Hermes's own ``agent.account_usage`` fetchers (the same
path as ``hermes usage``). SuperGrok has no Hermes fetcher, so it is read from the Grok CLI billing
endpoint with Hermes's own ``xai-oauth`` login, taken from the credential pool (which refreshes it
under Hermes's lock), never from the Grok CLI's 12-hour token. Antigravity asks the official ``agy``
CLI to run ``/usage``, which that CLI handles itself outside generation.
"""
from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import re
import subprocess
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from typing import Any, Callable, Optional

try:  # loaded as a Hermes plugin package
    from . import pace
except ImportError:  # loaded flat (tests)
    import pace  # type: ignore

SUPERGROK_BILLING_URL = "https://cli-chat-proxy.grok.com/v1/billing?format=credits"
LOGGER = logging.getLogger(__name__)


def _now_iso() -> str:
    return datetime.now(UTC).isoformat()


def _iso(dt: Optional[datetime]) -> Optional[str]:
    return dt.isoformat() if dt else None


def _failed(sub_id: str, error: str) -> dict[str, Any]:
    return {"id": sub_id, "status": "failed", "attempted_at": _now_iso(), "error": error[:200]}


def _from_snapshot(sub_id: str, snapshot, classify: Callable[[str], Optional[str]]) -> dict[str, Any]:
    if snapshot is None:
        return _failed(sub_id, "no usage returned")
    if getattr(snapshot, "unavailable_reason", None):
        return _failed(sub_id, str(snapshot.unavailable_reason))
    windows = []
    for w in snapshot.windows:
        kind = classify(w.label or "")
        if kind is None:
            continue
        windows.append({"kind": kind, "label": w.label, "used_percent": w.used_percent, "reset_at": _iso(w.reset_at)})
    return {"id": sub_id, "status": "ok", "attempted_at": _now_iso(),
            "observed_at": snapshot.fetched_at.isoformat(), "plan": snapshot.plan,
            "windows": windows, "details": list(snapshot.details)}


def _classify_claude(label: str) -> Optional[str]:
    low = label.lower()
    if low == "current week":
        return "week"
    if low == "current session":
        return "short"
    return None  # model-specific weeks (Fable, Opus) are shown by Hermes but not paced


def _classify_codex(label: str) -> Optional[str]:
    low = label.lower()
    if "week" in low:
        return "week"
    if "5h" in low or "5-hour" in low or "hour" in low or "session" in low:
        return "short"
    return None


def read_claude(provider: str = "claude-subscription-directsdk-experimental") -> dict[str, Any]:
    from agent.account_usage import fetch_account_usage
    try:
        return _from_snapshot("claude", fetch_account_usage(provider), _classify_claude)
    except Exception as exc:  # a reader never breaks the collector
        return _failed("claude", f"{type(exc).__name__}: {exc}")


def read_codex() -> dict[str, Any]:
    from agent.account_usage import fetch_account_usage
    try:
        return _from_snapshot("codex", fetch_account_usage("openai-codex"), _classify_codex)
    except Exception as exc:
        return _failed("codex", f"{type(exc).__name__}: {exc}")


_MONEY = r"\$([0-9][0-9,]*\.?[0-9]*)"


def parse_openrouter_details(details: list[str]) -> dict[str, Optional[float]]:
    out: dict[str, Optional[float]] = {"balance": None, "today": None, "week": None, "month": None}
    text = " ".join(details)
    m = re.search(r"Credits balance:\s*" + _MONEY, text)
    if m:
        out["balance"] = float(m.group(1).replace(",", ""))
    for key, word in (("today", "today"), ("week", "this week"), ("month", "this month")):
        m = re.search(_MONEY + r"\s+" + word, text)
        if m:
            out[key] = float(m.group(1).replace(",", ""))
    return out


def read_openrouter() -> dict[str, Any]:
    from agent.account_usage import fetch_account_usage
    try:
        snap = fetch_account_usage("openrouter")
    except Exception as exc:
        return _failed("openrouter", f"{type(exc).__name__}: {exc}")
    if snap is None or getattr(snap, "unavailable_reason", None):
        return _failed("openrouter", str(getattr(snap, "unavailable_reason", None) or "no usage returned"))
    return {"id": "openrouter", "status": "ok", "attempted_at": _now_iso(),
            "observed_at": snap.fetched_at.isoformat(), "spend": parse_openrouter_details(list(snap.details))}


def parse_supergrok_billing(body: dict[str, Any]) -> dict[str, Any]:
    cfg = body.get("config") if isinstance(body.get("config"), dict) else {}
    period = cfg.get("currentPeriod") if isinstance(cfg.get("currentPeriod"), dict) else {}
    used = cfg.get("creditUsagePercent")
    windows = []
    if isinstance(used, (int, float)) and period.get("end"):
        windows.append({"kind": "week", "label": "Week", "used_percent": float(used), "reset_at": period.get("end"),
                        "start_at": period.get("start")})
    products = [{"product": p.get("product"), "used_percent": p.get("usagePercent")}
                for p in cfg.get("productUsage") or [] if isinstance(p, dict)]
    return {"windows": windows, "products": products}


def _xai_token() -> str:
    from agent.credential_pool import load_pool
    entry = load_pool("xai-oauth").select()
    if entry is None:
        raise RuntimeError("no xai-oauth login in the credential pool")
    return entry.runtime_api_key


def read_supergrok(token_fn: Callable[[], str] = _xai_token, timeout: float = 20.0) -> dict[str, Any]:
    try:
        token = token_fn()
        req = urllib.request.Request(SUPERGROK_BILLING_URL, headers={
            "Authorization": "Bearer " + token, "Accept": "application/json", "X-XAI-Token-Auth": "xai-grok-cli"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = json.loads(resp.read().decode())
    except Exception as exc:
        code = getattr(exc, "code", None)
        return _failed("supergrok", f"HTTP {code}" if code else f"{type(exc).__name__}: {exc}")
    parsed = parse_supergrok_billing(body)
    return {"id": "supergrok", "status": "ok", "attempted_at": _now_iso(), "observed_at": _now_iso(),
            "plan": None, **parsed}


# ``/usage`` is handled by the agy CLI itself, outside model generation. Auth stays inside that CLI.
AGY_TIMEOUT_S = 20.0
_AGY_ARGV = ("--print", "/usage", "--output-format", "json")
_AGY_MAX_BYTES = 262144
_USAGE_COUNTERS = ("input_tokens", "output_tokens", "thinking_tokens", "cache_read_tokens", "total_tokens")
_BUCKET_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,64}$")
_WINDOW = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,15}$")
_TEXT_LIMIT = 80


def _agy_executable() -> Optional[str]:
    from hermes_platform.resolver.core import locate_command
    found = locate_command("agy")
    if not found.found:
        return None
    command = found.command
    return command[0] if command else None


def _fraction(value: Any) -> Optional[float]:
    """A quota fraction in ``[0, 1]``. Booleans and non-finite numbers stay unknown."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if isinstance(value, int) and not 0 <= value <= 1:
        return None
    try:
        number = float(value)
    except OverflowError:
        return None
    if not math.isfinite(number) or number < 0 or number > 1:
        return None
    return number


def _short_text(value: Any, limit: int = _TEXT_LIMIT) -> Optional[str]:
    if not isinstance(value, str):
        return None
    text = " ".join(value.split())
    if not text:
        return None
    return text[:limit]


def _reset_at(value: Any) -> Optional[str]:
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    return text


def _zero_inference(payload: dict[str, Any]) -> bool:
    if payload.get("status") != "SUCCESS" or payload.get("conversation_id") != "":
        return False
    turns = payload.get("num_turns")
    if isinstance(turns, bool) or turns != 0:
        return False
    usage = payload.get("usage")
    if not isinstance(usage, dict):
        return False
    for key in _USAGE_COUNTERS:
        value = usage.get(key)
        if isinstance(value, bool) or value != 0:
            return False
    command = payload.get("command")
    return isinstance(command, dict) and command.get("name") == "usage"


def _bucket(item: Any) -> Optional[dict[str, Any]]:
    if not isinstance(item, dict):
        return None
    ident = item.get("id")
    if not isinstance(ident, str) or _BUCKET_ID.fullmatch(ident) is None:
        return None
    window = item.get("window")
    if not isinstance(window, str) or _WINDOW.fullmatch(window) is None:
        window = None
    return {"id": ident, "name": _short_text(item.get("name")), "window": window,
            "remaining_fraction": _fraction(item.get("remaining_fraction")),
            "reset_at": _reset_at(item.get("reset_time"))}


def _group(item: Any) -> Optional[dict[str, Any]]:
    if not isinstance(item, dict):
        return None
    name = _short_text(item.get("name"))
    buckets = item.get("buckets")
    if not name or not isinstance(buckets, list):
        return None
    return {"name": name, "buckets": [bucket for item in buckets if (bucket := _bucket(item))]}


def parse_agy_usage(payload: Any) -> dict[str, Any]:
    """Normalize one ``/usage`` payload. The error string never includes the body."""
    if not isinstance(payload, dict):
        return {"ok": False, "error": "agy usage returned malformed data"}
    if not _zero_inference(payload):
        return {"ok": False, "error": "agy usage did not return a quota result"}
    command = payload.get("command")
    data = command.get("data") if isinstance(command, dict) else None
    raw_groups = data.get("groups") if isinstance(data, dict) else None
    if not isinstance(raw_groups, list):
        return {"ok": False, "error": "agy usage returned malformed data"}
    if not raw_groups:
        return {"ok": False, "error": "agy usage returned no quota data"}
    parsed = [group for item in raw_groups if (group := _group(item))]
    if not parsed:
        return {"ok": False, "error": "agy usage returned no quota data"}
    return {"ok": True, "groups": parsed}


def _stdout_bytes(completed: Any) -> Optional[bytes]:
    stdout = getattr(completed, "stdout", None)
    if isinstance(stdout, str):
        return stdout.encode("utf-8", "replace")
    if isinstance(stdout, bytes):
        return stdout
    return None


def read_agy() -> dict[str, Any]:
    """Read Antigravity quota. A failure carries a fixed reason, never command output."""
    try:
        executable = _agy_executable()
    except Exception:
        return _failed("agy", "agy not found")
    if not executable:
        return _failed("agy", "agy not found")
    try:
        completed = subprocess.run(  # noqa: UP022 - stdin stays closed while both streams are captured
            [executable, *_AGY_ARGV], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, timeout=AGY_TIMEOUT_S, check=False)
    except subprocess.TimeoutExpired:
        return _failed("agy", "agy usage timed out")
    except OSError:
        return _failed("agy", "agy usage unavailable")
    except Exception:
        return _failed("agy", "agy usage unavailable")
    if getattr(completed, "returncode", None) != 0:
        return _failed("agy", "agy usage failed")
    raw = _stdout_bytes(completed)
    if not raw or len(raw) > _AGY_MAX_BYTES:
        return _failed("agy", "agy usage returned malformed data")
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return _failed("agy", "agy usage returned malformed data")
    parsed = parse_agy_usage(payload)
    if not parsed["ok"]:
        return _failed("agy", str(parsed["error"]))
    return {"id": "agy", "status": "ok", "attempted_at": _now_iso(), "observed_at": _now_iso(),
            "groups": parsed["groups"]}


READERS: dict[str, Callable[[], dict[str, Any]]] = {
    "claude": read_claude, "codex": read_codex, "supergrok": read_supergrok, "agy": read_agy,
}


# ---------------------------------------------------------- Antigravity named logins
#
# Optional multi-login meter projection (DER-1041). Every check is read-only:
# ``login --status``, ``models`` and the zero-inference ``/usage`` query, each
# against one explicit login root. Nothing here reads credentials or prompt text.

_ACCOUNT_ID = re.compile(r"^[a-z][a-z0-9_-]{0,47}$")
_ACCOUNT_KEYS = frozenset({"label", "priority", "gemini_dir", "reserve"})
_MISSING = object()
_MODEL_ID = re.compile(r"^[A-Za-z0-9_.-]+$")
_EFFORT_SUFFIXES = ("-xhigh", "-high", "-medium", "-low")
_NOT_SIGNED_IN = re.compile(
    r"not signed in|not logged in|signed out|logged out|login required|run ['\"]?agy login",
    re.IGNORECASE,
)
_ACCOUNT_LABEL_MAX = 64
_FUTURE_SKEW_S = 300.0
_CLI_TEXT_LIMIT = 4096
# Independent login roots run concurrently so several slow logins cannot
# consume the collector's 180 s oneshot budget; status/models/usage inside one
# root stay sequential. Bounded workers, never an account-count cutoff.
_ACCOUNT_WORKERS = 4


def _account_worker_count(count: int) -> int:
    if isinstance(count, bool) or not isinstance(count, int) or count < 1:
        return 1
    return max(1, min(_ACCOUNT_WORKERS, count))


def _load_root_config() -> dict[str, Any]:
    try:
        from hermes_cli.config import load_config_readonly
        loaded = load_config_readonly()
        return loaded if isinstance(loaded, dict) else {}
    except (ImportError, OSError, ValueError, TypeError, RuntimeError) as exc:
        LOGGER.debug("model-routing readonly config load failed: %s", type(exc).__name__)
    try:
        from hermes_cli.config import load_config
        loaded = load_config()
        return loaded if isinstance(loaded, dict) else {}
    except (ImportError, OSError, ValueError, TypeError, RuntimeError) as exc:
        LOGGER.debug("model-routing config load failed: %s", type(exc).__name__)
        return {}


def _accounts_config_raw(config: Any) -> tuple[str, Any]:
    """Find ``plugins.entries.hermes-agy.accounts`` the way the selector reads it.

    Returns ``("absent", None)`` for an unconfigured or empty block,
    ``("present", mapping)`` for configured accounts, or ``("error", None)``
    when a container on the lookup path has the wrong shape (fail closed).
    """
    if not isinstance(config, dict):
        return ("error", None)
    plugins = config.get("plugins")
    if plugins is None:
        return ("absent", None)
    if not isinstance(plugins, dict):
        return ("error", None)
    entries = plugins.get("entries")
    if entries is None:
        return ("absent", None)
    if not isinstance(entries, dict):
        return ("error", None)
    if "hermes-agy" not in entries:
        return ("absent", None)
    entry = entries.get("hermes-agy")
    if entry is None:
        return ("absent", None)
    if not isinstance(entry, dict):
        return ("error", None)
    for nested_key in ("config", "settings"):
        nested = entry.get(nested_key)
        if nested_key in entry and nested is not None and not isinstance(nested, dict):
            return ("error", None)
    for container_key in (None, "config", "settings"):
        container: Any = entry if container_key is None else entry.get(container_key)
        if not isinstance(container, dict) or "accounts" not in container:
            continue
        value = container.get("accounts")
        if value is None:
            return ("absent", None)
        if isinstance(value, (dict, list, tuple, str)) and len(value) == 0:
            return ("absent", None)
        if not isinstance(value, dict):
            return ("error", None)
        return ("present", value)
    return ("absent", None)


def _parse_account_specs(raw_accounts: dict[str, Any]) -> list[dict[str, Any]]:
    """Validate the whole accounts mapping strictly; any bad entry raises ``ValueError``.

    Mirrors the selector's validation so both lanes agree on what is configured.
    """
    specs: list[dict[str, Any]] = []
    seen_dirs: set[str] = set()
    seen_real: set[str] = set()
    home = os.path.expanduser("~")
    default_gemini = os.path.normpath(os.path.join(home, ".gemini")) if home else ""
    default_real = os.path.realpath(default_gemini) if default_gemini else ""
    for raw_id, raw_spec in raw_accounts.items():
        if not isinstance(raw_id, str) or _ACCOUNT_ID.fullmatch(raw_id) is None:
            raise ValueError("invalid account id")
        if not isinstance(raw_spec, dict):
            raise ValueError("account entry must be an object")
        if any(key not in _ACCOUNT_KEYS for key in raw_spec):
            raise ValueError("unsupported account keys")
        label = raw_id
        if "label" in raw_spec and raw_spec.get("label") is not None:
            raw_label = raw_spec.get("label")
            if not isinstance(raw_label, str):
                raise ValueError("label must be a string")
            label = raw_label.strip()
            if (not label or len(label) > _ACCOUNT_LABEL_MAX or "@" in label
                    or any(ord(ch) < 32 or ord(ch) == 127 for ch in label)):
                raise ValueError("label must be a short public alias")
        priority = 0
        if "priority" in raw_spec and raw_spec.get("priority") is not None:
            raw_priority = raw_spec.get("priority")
            if isinstance(raw_priority, bool) or not isinstance(raw_priority, int) or raw_priority < 0:
                raise ValueError("priority must be a nonnegative integer")
            priority = raw_priority
        if "reserve" in raw_spec and not isinstance(raw_spec.get("reserve"), bool):
            raise ValueError("reserve must be a boolean")
        raw_dir = raw_spec.get("gemini_dir", _MISSING)
        if raw_id == "default":
            if raw_dir is not _MISSING and raw_dir is not None:
                raise ValueError("default must not supply a directory")
            specs.append({"id": "default", "default": True, "label": label,
                          "priority": priority, "root_id": "default", "dir": None})
            continue
        if (raw_dir is _MISSING or not isinstance(raw_dir, str) or not raw_dir.strip()
                or "\x00" in raw_dir or not os.path.isabs(raw_dir)):
            raise ValueError("gemini_dir must be an absolute directory")
        normalized = os.path.normpath(raw_dir)
        real = os.path.realpath(normalized)
        if default_gemini and (normalized == default_gemini or real == default_real):
            raise ValueError("gemini_dir duplicates the default login")
        if normalized in seen_dirs or real in seen_real:
            raise ValueError("gemini_dir duplicates another login")
        seen_dirs.add(normalized)
        seen_real.add(real)
        specs.append({"id": raw_id, "default": False, "label": label,
                      "priority": priority,
                      "root_id": hashlib.sha256(real.encode("utf-8")).hexdigest(),
                      "dir": normalized})
    return specs


def _agy_cli_prefix(gemini_dir: Optional[str]) -> list[str]:
    return [f"--gemini_dir={gemini_dir}"] if gemini_dir else []


def _agy_run_argv(executable: str, args: list[str]) -> Any:
    try:
        return subprocess.run(  # noqa: UP022 - stdin stays closed while both streams are captured
            [executable, *args], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, timeout=AGY_TIMEOUT_S, check=False)
    except (OSError, subprocess.SubprocessError, ValueError):
        return None


def _agy_process_text(completed: Any) -> str:
    chunks: list[str] = []
    for stream in (getattr(completed, "stdout", None), getattr(completed, "stderr", None)):
        if isinstance(stream, bytes):
            chunks.append(stream[:_CLI_TEXT_LIMIT].decode("utf-8", "replace"))
        elif isinstance(stream, str):
            chunks.append(stream[:_CLI_TEXT_LIMIT])
    return " ".join(chunks)


def _agy_login_status(executable: str, gemini_dir: Optional[str]) -> str:
    """Return ``ok``, ``signed_out`` or ``failed`` from ``agy login --status``."""
    proc = _agy_run_argv(executable, _agy_cli_prefix(gemini_dir) + ["login", "--status"])
    if proc is None:
        return "failed"
    code = getattr(proc, "returncode", None)
    if not isinstance(code, int) or isinstance(code, bool):
        return "failed"
    if code == 0:
        return "ok"
    if _NOT_SIGNED_IN.search(_agy_process_text(proc)):
        return "signed_out"
    return "failed"


def _parse_agy_models(text: str) -> list[str]:
    models: list[str] = []
    seen: set[str] = set()
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or "\t" not in line:
            continue
        model_part = line.split("\t", 1)[0].strip()
        if not model_part or _MODEL_ID.fullmatch(model_part) is None:
            continue
        lowered = model_part.lower()
        family = model_part
        for suffix in _EFFORT_SUFFIXES:
            if lowered.endswith(suffix) and len(model_part) > len(suffix):
                family = model_part[: -len(suffix)]
                break
        key = family.casefold()
        if key in seen:
            continue
        seen.add(key)
        models.append(family)
    return models


def _agy_models(executable: str, gemini_dir: Optional[str]) -> Optional[list[str]]:
    proc = _agy_run_argv(executable, _agy_cli_prefix(gemini_dir) + ["models"])
    if proc is None or getattr(proc, "returncode", None) != 0:
        return None
    raw = _stdout_bytes(proc)
    if not raw or len(raw) > _AGY_MAX_BYTES:
        return None
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return None
    models = _parse_agy_models(text)
    return models or None


def _agy_usage_groups(executable: str, gemini_dir: Optional[str]) -> Optional[list[dict[str, Any]]]:
    proc = _agy_run_argv(executable, _agy_cli_prefix(gemini_dir) + list(_AGY_ARGV))
    if proc is None or getattr(proc, "returncode", None) != 0:
        return None
    raw = _stdout_bytes(proc)
    if not raw or len(raw) > _AGY_MAX_BYTES:
        return None
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError):
        return None
    parsed = parse_agy_usage(payload)
    if not parsed["ok"]:
        return None
    return parsed["groups"]


def _scoring_cfg(cfg: Any) -> dict[str, Any]:
    merged = dict(pace.DEFAULTS)
    reserve = dict(pace.DEFAULTS["reserve"])
    if isinstance(cfg, dict):
        for key, value in cfg.items():
            if key != "reserve":
                merged[key] = value
        if isinstance(cfg.get("reserve"), dict):
            reserve.update(cfg["reserve"])
    merged["reserve"] = reserve
    return merged


def _stale_after_s(cfg: dict[str, Any]) -> int:
    value = cfg.get("stale_after_s")
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        value = pace.DEFAULTS["stale_after_s"]
    try:
        number = int(value)
    except (TypeError, ValueError, OverflowError):
        return int(pace.DEFAULTS["stale_after_s"])
    return max(0, number)


def _account_pools(groups: list[dict[str, Any]], observed_at: str, now: datetime,
                   cfg: dict[str, Any]) -> dict[str, dict[str, Any]]:
    pools: dict[str, dict[str, Any]] = {}
    for pool_id, matcher in pace.AGY_POOLS:
        group = next((g for g in groups if matcher(g)), None)
        if group is None:
            continue
        windows = pace.agy_group_windows(group)
        reading = {"id": pool_id, "status": "ok", "observed_at": observed_at, "windows": windows}
        score = pace.assess(reading, now, cfg)
        health = pace.pool_health(score, policy_status=None, cfg=cfg)
        eligible = bool(score.get("eligible"))
        buckets = [b for b in group.get("buckets") or [] if isinstance(b, dict)]
        # Weekly window: a reset in the past means the reported fraction belongs to a
        # rolled window, so remaining is unknown (never reported as 0).
        weekly_left: Optional[float] = None
        weekly_reset_at: Optional[str] = None
        weekly_buckets = [b for b in buckets if b.get("window") == "weekly"]
        valid_weekly = [b for b in weekly_buckets if pace.remaining_percent(b.get("remaining_fraction")) is not None]
        week_bucket = valid_weekly[0] if valid_weekly else (weekly_buckets[0] if weekly_buckets else None)
        if week_bucket is not None:
            fraction = pace.remaining_percent(week_bucket.get("remaining_fraction"))
            reset_raw = week_bucket.get("reset_at")
            reset_dt = pace.parse_ts(reset_raw)
            if fraction is not None:
                if reset_dt is not None:
                    if reset_dt > now:
                        weekly_left = fraction
                        weekly_reset_at = reset_raw
                else:
                    # Preserve the reported weekly balance (including 0.0) when no
                    # reset date is published; never invent a reset or pace. Health
                    # and eligibility still come from pace.assess (incomplete
                    # measurement without reset stays ineligible unless unused 100%).
                    weekly_left = fraction
            elif reset_dt is not None and reset_dt > now:
                weekly_reset_at = reset_raw
        # Short window: expired buckets are skipped; the tightest live one speaks.
        short_left: Optional[float] = None
        short_reset_at: Optional[str] = None
        best: Optional[tuple[float, Optional[str]]] = None
        for bucket in buckets:
            if bucket.get("window") != "5h":
                continue
            reset_raw = bucket.get("reset_at")
            reset_dt = pace.parse_ts(reset_raw)
            if reset_dt is not None and reset_dt <= now:
                continue
            if short_reset_at is None and reset_dt is not None:
                short_reset_at = reset_raw
            fraction = pace.remaining_percent(bucket.get("remaining_fraction"))
            if fraction is None:
                continue
            live_reset = reset_raw if reset_dt is not None and reset_dt > now else None
            if best is None or fraction < best[0]:
                best = (fraction, live_reset)
        if best is not None:
            short_left, short_reset_at = best
        pace_value = score.get("p_points") if score.get("fresh") else None
        if isinstance(pace_value, bool) or not isinstance(pace_value, (int, float)) or not math.isfinite(float(pace_value)):
            pace_value = None
        pools[pool_id] = {
            "health": health, "eligible": eligible,
            "weekly_left": weekly_left, "short_left": short_left,
            "weekly_reset_at": weekly_reset_at, "short_reset_at": short_reset_at,
            "pace": float(pace_value) if pace_value is not None else None,
        }
    return pools


def _clean_prev_models(value: Any) -> Optional[list[str]]:
    if not isinstance(value, list):
        return None
    out = [item for item in value if isinstance(item, str) and _MODEL_ID.fullmatch(item)]
    return out or None


def _clean_prev_pools(value: Any) -> dict[str, dict[str, Any]]:
    if not isinstance(value, dict):
        return {}
    out: dict[str, dict[str, Any]] = {}
    for pool_id in ("agy-gemini", "agy-3p"):
        pool = value.get(pool_id)
        if not isinstance(pool, dict):
            continue
        entry: dict[str, Any] = {}
        for key in ("health", "eligible", "weekly_left", "short_left",
                    "weekly_reset_at", "short_reset_at", "pace"):
            if key in pool:
                entry[key] = pool[key]
        out[pool_id] = entry
    return out


def _account_base(spec: dict[str, Any], status: str, observed_at: Optional[str],
                  pools: dict[str, Any]) -> dict[str, Any]:
    return {"label": spec["label"], "priority": spec["priority"], "root_id": spec["root_id"],
            "status": status, "observed_at": observed_at, "pools": pools}


def _failed_account(spec: dict[str, Any], previous: dict[str, Any], now: datetime) -> dict[str, Any]:
    prev = previous.get(spec["id"])
    if isinstance(prev, dict) and prev.get("root_id") == spec["root_id"]:
        observed_raw = prev.get("observed_at")
        observed = pace.parse_ts(observed_raw)
        if observed is not None and (observed - now).total_seconds() <= _FUTURE_SKEW_S:
            entry = _account_base(spec, "failed", observed_raw if isinstance(observed_raw, str) else None,
                                  _clean_prev_pools(prev.get("pools")))
            models = _clean_prev_models(prev.get("models"))
            if models is not None:
                entry["models"] = models
            return entry
    return _account_base(spec, "failed", None, {})


def _safe_account_entry(spec: dict[str, Any], status: Optional[str], observed_at: Optional[str],
                        models: Optional[list[str]], groups: Any, now: datetime,
                        cfg: dict[str, Any], previous: dict[str, Any]) -> dict[str, Any]:
    if status == "signed_out":
        return _account_base(spec, "signed_out", observed_at, {})
    if status != "ok":
        return _failed_account(spec, previous, now)
    pools = _account_pools(groups, observed_at or "", now, cfg)
    entry = _account_base(spec, "ok", observed_at, pools)
    if models is not None:
        entry["models"] = models
    return entry


def read_agy_accounts(*, now: Optional[datetime] = None, legacy: Optional[dict[str, Any]] = None,
                      previous: Optional[dict[str, Any]] = None, cfg: Optional[dict[str, Any]] = None,
                      config: Optional[dict[str, Any]] = None, clock: Optional[Callable[[], datetime]] = None) -> Optional[dict[str, Any]]:
    """Read every configured Antigravity login once; total and side-effect free.

    Returns ``None`` when no multi-login accounts are configured, so the state
    file keeps its single-login shape. Otherwise returns the v1 projection.
    """
    moment = clock or (lambda: datetime.now(UTC))
    when = now or moment()
    try:
        scoring = _scoring_cfg(cfg)
        raw_config = config if config is not None else _load_root_config()
        status, raw_accounts = _accounts_config_raw(raw_config)
        if status == "absent":
            return None
    except (ImportError, OSError, TypeError, ValueError, AttributeError, RuntimeError):
        return None
    payload: dict[str, Any] = {"schema": 1, "stale_after_s": _stale_after_s(scoring), "accounts": {}}
    if status == "error" or not isinstance(raw_accounts, dict):
        return payload
    try:
        specs = _parse_account_specs(raw_accounts)
    except (ValueError, TypeError, KeyError, AttributeError, RuntimeError):
        return payload
    prev_accounts = previous.get("accounts") if isinstance(previous, dict) and isinstance(previous.get("accounts"), dict) else {}
    try:
        executable = _agy_executable()
    except (ImportError, OSError, ValueError, RuntimeError):
        executable = None
    def check_spec(spec: dict[str, Any]) -> tuple[str, dict[str, Any]]:
        try:
            if not executable:
                return spec["id"], _failed_account(spec, prev_accounts, when)
            if spec["default"]:
                entry = _read_default_account(spec, executable, legacy, prev_accounts, when, scoring, moment)
            else:
                entry = _read_named_account(spec, executable, prev_accounts, when, scoring, moment)
            return spec["id"], entry
        except Exception:  # health: allow BLE001 -- per-account boundary isolates one account read/parse failure
            return spec["id"], _failed_spec_entry(spec, prev_accounts, when)

    if specs:
        workers = _account_worker_count(len(specs))
        if workers <= 1:
            checked = [check_spec(spec) for spec in specs]
        else:
            try:
                with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="agy-account") as pool:
                    checked = list(pool.map(check_spec, specs))
            except (OSError, RuntimeError, ValueError):
                checked = [check_spec(spec) for spec in specs]
        for account_id, entry in checked:
            payload["accounts"][account_id] = entry
    return payload


def _failed_spec_entry(spec: dict[str, Any], prev_accounts: dict[str, Any],
                       when: datetime) -> dict[str, Any]:
    try:
        return _failed_account(spec, prev_accounts, when)
    except Exception:  # health: allow BLE001 -- last-resort failed entry must never abort the account projection
        return {"label": spec.get("label", "?"),
                "priority": spec.get("priority", 0),
                "root_id": spec.get("root_id", ""),
                "status": "failed", "observed_at": None, "pools": {}}


def _read_default_account(spec: dict[str, Any], executable: str, legacy: Optional[dict[str, Any]],
                          previous: dict[str, Any], when: datetime, cfg: dict[str, Any],
                          moment: Callable[[], datetime]) -> dict[str, Any]:
    status = _agy_login_status(executable, None)
    if status == "signed_out":
        return _safe_account_entry(spec, "signed_out", moment().isoformat(), None, None, when, cfg, previous)
    if status != "ok":
        return _failed_account(spec, previous, when)
    models = _agy_models(executable, None)
    legacy_ok = isinstance(legacy, dict) and legacy.get("status") == "ok" and isinstance(legacy.get("groups"), list)
    if not legacy_ok:
        return _failed_account(spec, previous, when)
    observed_raw = legacy.get("observed_at")
    observed = pace.parse_ts(observed_raw)
    observed_at = observed_raw if observed is not None and isinstance(observed_raw, str) else moment().isoformat()
    return _safe_account_entry(spec, "ok", observed_at, models, legacy["groups"], when, cfg, previous)


def _read_named_account(spec: dict[str, Any], executable: str, previous: dict[str, Any],
                        when: datetime, cfg: dict[str, Any],
                        moment: Callable[[], datetime]) -> dict[str, Any]:
    gemini_dir = spec["dir"]
    status = _agy_login_status(executable, gemini_dir)
    if status == "signed_out":
        return _safe_account_entry(spec, "signed_out", moment().isoformat(), None, None, when, cfg, previous)
    if status != "ok":
        return _failed_account(spec, previous, when)
    models = _agy_models(executable, gemini_dir)
    groups = _agy_usage_groups(executable, gemini_dir)
    if groups is None:
        return _failed_account(spec, previous, when)
    observed_at = moment().isoformat()
    return _safe_account_entry(spec, "ok", observed_at, models, groups, when, cfg, previous)


# ---------------------------------------------------------- Cheaper Inference rates
#
# Pay-per-use prices, not a quota: the catalog the account pays, filtered to the models this
# Hermes is configured to use through ``custom:cheaperinference``. One read-only GET, no tokens.

CHEAPER_MODELS_URL = "https://api.cheaperinference.com/v1/models"
CHEAPER_USAGE_URL = "https://api.cheaperinference.com/v1/usage/daily"
CHEAPER_BALANCE_URL = "https://api.cheaperinference.com/v1/account/balance"
CHEAPER_MAX_BYTES = 8 * 1024 * 1024
CHEAPER_TIMEOUT_S = 20.0
_CHEAPER_KEY_ENVS = ("CHEAPERINFERENCE_API_KEY", "CI_MCP_BEARER_TOKEN")


def _cheaper_token() -> Optional[str]:
    for name in _CHEAPER_KEY_ENVS:
        value = os.environ.get(name)
        if value and value.strip():
            return value.strip()
    return None


def _configured_model_ids(value: Any) -> list[str]:
    """Model ids from a ``models:`` block in any supported shape.

    ``[model-a, model-b]``, ``[{id: model-a}, {id: model-b}]`` and
    ``{model-a: {}, model-b: {extra_body: {...}}}`` all read the same way, so a per-model
    body (or other metadata) never hides a configured model from the reader.
    """
    if isinstance(value, str):
        return [value.strip()] if value.strip() else []
    if isinstance(value, dict):
        return [str(k).strip() for k in value if str(k).strip() and not str(k).startswith("__")]
    ids: list[str] = []
    for item in value if isinstance(value, (list, tuple)) else ():
        if isinstance(item, str) and item.strip():
            ids.append(item.strip())
            continue
        if isinstance(item, dict):
            model_id = item.get("id") if isinstance(item.get("id"), str) and item.get("id").strip() else item.get("name")
            if isinstance(model_id, str) and model_id.strip():
                ids.append(model_id.strip())
    return ids


def cheaper_configured_models(cfg: Optional[dict[str, Any]] = None) -> list[str]:
    """The model ids this Hermes routes through Cheaper Inference, in config order."""
    if cfg is None:
        try:
            from hermes_cli.config import load_config
            cfg = load_config() or {}
        except Exception:
            cfg = {}
    entry = ((cfg or {}).get("providers") or {}).get("cheaperinference") or {}
    models = _configured_model_ids(entry.get("models"))
    default = (cfg or {}).get("model") or {}
    default_model = default.get("default") if isinstance(default, dict) else None
    if isinstance(default_model, str) and default_model and default_model not in models:
        models.append(default_model)
    return models


def cheaper_active_model(cfg: Optional[dict[str, Any]] = None) -> Optional[str]:
    """The configured default model, when it runs through Cheaper Inference."""
    if cfg is None:
        try:
            from hermes_cli.config import load_config
            cfg = load_config() or {}
        except Exception:
            cfg = {}
    default = (cfg or {}).get("model") or {}
    model = default.get("default") if isinstance(default, dict) else None
    provider = default.get("provider") if isinstance(default, dict) else None
    if isinstance(model, str) and model in cheaper_configured_models(cfg) and isinstance(provider, str) \
            and "cheaperinference" in provider:
        return model
    return None


def _price(value: Any) -> Optional[float]:
    if isinstance(value, bool):
        return None
    if isinstance(value, int) and value.bit_length() > 1024:
        return None  # 2**1024 and larger cannot become a finite float
    try:
        if isinstance(value, (int, float)) or (isinstance(value, str) and value.strip()):
            number = float(value)
        else:
            return None
    except (OverflowError, ValueError):
        return None
    return number if math.isfinite(number) and number >= 0 else None


def _provider_name(value: Any) -> str:
    return value if isinstance(value, str) else ""


def parse_cheaper_models(payload: Any, wanted: list[str]) -> list[dict[str, Any]]:
    """Rows for the configured models, in config order. Unknown or unpriced models are skipped."""
    if not isinstance(payload, dict) or not isinstance(payload.get("data"), list):
        return []
    by_id: dict[str, dict[str, Any]] = {}
    for item in payload["data"]:
        if not isinstance(item, dict) or not isinstance(item.get("id"), str):
            continue
        pricing = item.get("pricing")
        if not isinstance(pricing, dict):
            continue
        input_price = _price(pricing.get("input_per_million"))
        output_price = _price(pricing.get("output_per_million"))
        if input_price is None or output_price is None:
            continue
        row = {
            "id": item["id"],
            "provider": _provider_name(item.get("provider")) or _provider_name(item.get("owned_by")),
            "input": input_price,
            "output": output_price,
            "list_input": _price(pricing.get("list_input_per_million")),
            "list_output": _price(pricing.get("list_output_per_million")),
            "discount": _price(pricing.get("discount_percent")),
            "free": bool(item.get("is_free")),
        }
        by_id[item["id"]] = row
    rows = []
    for model_id in wanted:
        row = by_id.get(model_id)
        if row is not None:
            rows.append(row)
    return rows


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Refuse redirects: the bearer token must never follow a Location to another host."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_CHEAPER_OPENER = urllib.request.build_opener(_NoRedirect)


def _cheaper_urlopen(req, timeout: float) -> bytes:
    with _CHEAPER_OPENER.open(req, timeout=timeout) as resp:
        return resp.read(CHEAPER_MAX_BYTES + 1)


def parse_cheaper_spend(payload: Any, now: datetime) -> Optional[dict[str, Any]]:
    """UTC week/day/month spend from the daily feed, the same shape OpenRouter reports.

    Balance needs ``account:read`` on the key; without it the balance stays unknown, never zero.
    """
    if not isinstance(payload, dict) or not isinstance(payload.get("daily_spend"), list):
        return None
    by_day: dict[str, float] = {}
    for row in payload["daily_spend"]:
        if not isinstance(row, dict):
            continue
        date = row.get("date")
        amount = _price(row.get("spend_usd"))
        if isinstance(date, str) and len(date) == 10 and amount is not None:
            by_day[date] = amount
    if not by_day:
        return None
    day = now.astimezone(UTC).date()
    monday = day - timedelta(days=day.weekday())
    first = day.replace(day=1)
    week = round(sum(v for d, v in by_day.items() if d >= monday.isoformat()), 6)
    month = round(sum(v for d, v in by_day.items() if d >= first.isoformat()), 6)
    return {"today": by_day.get(day.isoformat(), 0.0), "week": week, "month": month, "balance": None}


def _cheaper_get(url: str, token: str, timeout: float) -> Any:
    req = urllib.request.Request(url, headers={"Authorization": "Bearer " + token, "Accept": "application/json"})
    raw = _cheaper_urlopen(req, timeout)
    if not raw or len(raw) > CHEAPER_MAX_BYTES:
        raise ValueError("payload rejected")
    return json.loads(raw.decode("utf-8"))


# available_usd is what can still be spent; balance_usd includes money held for unsettled requests.
_BALANCE_KEYS = ("available_usd", "balance_usd", "wallet_balance_usd", "credits_usd", "balance")


def _find_balance(payload: Any, depth: int = 0) -> Optional[float]:
    """The wallet balance from an account payload; None when the shape is unknown."""
    if depth > 3:
        return None
    if isinstance(payload, dict):
        for key in _BALANCE_KEYS:
            if key in payload:
                amount = _price(payload[key])
                if amount is not None:
                    return amount
        for key in ("wallet", "account", "data"):
            if isinstance(payload.get(key), (dict, list)):
                found = _find_balance(payload[key], depth + 1)
                if found is not None:
                    return found
    elif isinstance(payload, list):
        for item in payload:
            found = _find_balance(item, depth + 1)
            if found is not None:
                return found
    return None


def read_cheaper_balance(token: str, timeout: float) -> Optional[float]:
    """Wallet balance, when the key carries ``account:read``. A missing scope stays unknown."""
    try:
        return _find_balance(_cheaper_get(CHEAPER_BALANCE_URL, token, timeout))
    except Exception:
        return None


def read_cheaper_inference(token_fn: Callable[[], Optional[str]] = _cheaper_token,
                           timeout: float = CHEAPER_TIMEOUT_S,
                           models_fn: Callable[[], list[str]] = cheaper_configured_models,
                           now: Optional[datetime] = None) -> dict[str, Any]:
    """Read Cheaper Inference spend and the rates for the models this Hermes uses.

    Total by design: any failure becomes a failed reading so the collector still writes state.
    Spend is the primary figure; the rate rows are detail that may be absent.
    """
    try:
        token = token_fn()
    except Exception:
        return _failed("cheaperinference", "key lookup failed")
    if not token:
        return _failed("cheaperinference", "no Cheaper Inference key")
    try:
        wanted = list(dict.fromkeys(models_fn()))
    except Exception:
        wanted = []
    moment = now or datetime.now(UTC)
    spend = None
    spend_error = None
    try:
        spend = parse_cheaper_spend(_cheaper_get(CHEAPER_USAGE_URL, token, timeout), moment)
        if spend is None:
            spend_error = "usage returned no daily spend"
        else:
            spend["balance"] = read_cheaper_balance(token, timeout)
    except Exception as exc:
        spend_error = f"usage unreadable ({type(exc).__name__})"
    rows: list[dict[str, Any]] = []
    active = None
    try:
        payload = _cheaper_get(CHEAPER_MODELS_URL, token, timeout) if wanted else None
        rows = parse_cheaper_models(payload, wanted) if payload is not None else []
        active = cheaper_active_model() if rows else None
    except Exception:
        rows, active = [], None
    if spend is None and not rows:
        return _failed("cheaperinference", spend_error or "no rates or spend")
    return {"id": "cheaperinference", "status": "ok", "attempted_at": _now_iso(), "observed_at": _now_iso(),
            "spend": spend, "spend_error": spend_error, "active_model": active, "models": rows}
