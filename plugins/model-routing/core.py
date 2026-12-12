"""Collector, state file and status rendering for model-routing.

State lives in ``<HERMES_HOME>/plugin-data/model-routing/state.json`` (written atomically, 0600) with a
small ``history.jsonl`` beside it (one line per sample, no prompt text, capped at ~2 MB).
"""
from __future__ import annotations

import json
import math
import os
import re
import sqlite3
import tempfile
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Callable, Optional

try:  # loaded as a Hermes plugin package
    from . import pace, readers
except ImportError:  # loaded flat (tests)
    import pace  # type: ignore
    import readers  # type: ignore

SCHEMA = 1
HISTORY_MAX_BYTES = 2 * 1024 * 1024

DEFAULT_CHEAPER_MODEL = "deepseek-v4.1-flash-1017"
DEFAULT_OPENROUTER_MODEL = "deepseek/deepseek-v4.1-flash-1017"

SUBSCRIPTIONS: dict[str, dict[str, Any]] = {
    "claude": {"name": "Claude", "plan": "Max 20x", "provider": "claude-subscription-directsdk-experimental",
               "model": "claude-opus-5-5"},
    "codex": {"name": "ChatGPT", "plan": "Pro Lite", "provider": "openai-codex", "model": "gpt-6.1-sol"},
    "supergrok": {"name": "SuperGrok", "plan": "Heavy", "provider": "xai-oauth", "model": "grok-4.7"},
    "agy-gemini": {"name": "Antigravity Gemini", "plan": None, "provider": "hermes-agy",
                   "model": "gemini-4-neon"},
    "agy-3p": {"name": "Antigravity Claude/GPT", "plan": None, "provider": "hermes-agy",
               "model": "claude-opus-5-5"},
}

DISPLAY_ONLY: frozenset[str] = frozenset()
DISPLAY_NAMES = {"agy": "Antigravity"}
ON_DEMAND_NAMES = {"cheaperinference": "Cheaper Inference", "openrouter": "OpenRouter"}


def _load_plugin_config() -> dict[str, Any]:
    """Read optional user overrides from config.yaml (plugins.entries.model-routing). Never throws."""
    try:
        from hermes_cli.config import load_config
        raw = load_config() or {}
    except Exception:
        return {}
    entry = ((raw.get("plugins") or {}).get("entries") or {}).get("model-routing")
    if not isinstance(entry, dict):
        return {}
    out: dict[str, Any] = {}
    for subkey in ("config", "settings"):
        block = entry.get(subkey)
        if isinstance(block, dict):
            out.update(block)
    for key in (
        "stale_after_s", "reset_grace_s", "latch_lead", "latch_samples",
        "on_demand_enter", "on_demand_exit", "short_window_min_left",
        "reserve", "reserve_only", "disabled_subscriptions",
    ):
        if key in entry:
            out[key] = entry[key]
    return out


def _effective_cfg(cfg: Optional[dict[str, Any]] = None) -> dict[str, Any]:
    overrides = _load_plugin_config() if cfg is None else dict(cfg)
    merged = dict(pace.DEFAULTS)
    reserve = dict(pace.DEFAULTS["reserve"])
    if isinstance(overrides.get("reserve"), dict):
        for k, v in overrides["reserve"].items():
            try:
                reserve[str(k)] = float(v)
            except (TypeError, ValueError):
                continue
    for k, v in overrides.items():
        if k != "reserve":
            merged[k] = v
    merged["reserve"] = reserve
    for list_key in ("disabled_subscriptions", "reserve_only"):
        raw_val = merged.get(list_key)
        if isinstance(raw_val, (list, tuple, set, frozenset)):
            merged[list_key] = frozenset(str(x).strip() for x in raw_val if isinstance(x, str) and x.strip())
        else:
            merged[list_key] = frozenset()
    return merged


def _cheaper_pick_model(cheaper: dict[str, Any]) -> str:
    active = cheaper.get("active_model")
    if isinstance(active, str) and active.strip():
        return active.strip()
    for row in cheaper.get("models") or []:
        if not isinstance(row, dict):
            continue
        mid = row.get("id")
        if isinstance(mid, str) and mid.startswith("deepseek") and not mid.endswith("-ultrafast"):
            return mid
    return DEFAULT_CHEAPER_MODEL


def _select_on_demand_pick(cheaper: dict[str, Any], orr: dict[str, Any]) -> Optional[dict[str, Any]]:
    if cheaper.get("status") == "ok":
        return {
            "subscription": "cheaperinference",
            "provider": "custom:cheaperinference",
            "model": _cheaper_pick_model(cheaper),
        }
    if orr.get("status") == "ok":
        return {
            "subscription": "openrouter",
            "provider": "openrouter",
            "model": DEFAULT_OPENROUTER_MODEL,
        }
    return None


def _pick_label(pick: dict[str, Any]) -> str:
    sub = pick.get("subscription") or ""
    if sub in SUBSCRIPTIONS:
        return str(SUBSCRIPTIONS[sub]["name"])
    if sub in ON_DEMAND_NAMES:
        return ON_DEMAND_NAMES[sub]
    return sub or "unknown"


def _hermes_home() -> Path:
    try:
        from hermes_constants import get_hermes_home
        return Path(get_hermes_home())
    except Exception:
        return Path(os.environ.get("HERMES_HOME") or Path.home() / ".hermes")


def data_dir() -> Path:
    d = _hermes_home() / "plugin-data" / "model-routing"
    d.mkdir(parents=True, exist_ok=True, mode=0o700)
    return d


def load_state(path: Optional[Path] = None) -> dict[str, Any]:
    path = path or data_dir() / "state.json"
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return {}


def _write_atomic(path: Path, data: dict[str, Any]) -> None:
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".state-", suffix=".json")
    try:
        with os.fdopen(fd, "w") as fh:
            json.dump(data, fh, indent=1, sort_keys=True)
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


def _agy_pool_week_resets(reading: Optional[dict[str, Any]]) -> dict[str, str]:
    if not isinstance(reading, dict):
        return {}
    out: dict[str, str] = {}
    for pool_id, pool_reading in pace.agy_pool_readings(reading).items():
        week = next((w for w in pool_reading.get("windows", []) if w.get("kind") == "week"), None)
        if week and isinstance(week.get("reset_at"), str) and week["reset_at"]:
            out[pool_id] = week["reset_at"]
    return out


def _merge_reading(prev: Optional[dict[str, Any]], new: dict[str, Any]) -> dict[str, Any]:
    """Keep the last good reading when a read fails; remember the previous week's reset for grace."""
    if new.get("status") == "ok":
        merged = dict(new)
        if new.get("id") == "agy":
            prev_map = dict((prev or {}).get("previous_week_reset_at_by_pool") or {})
            prev_resets = _agy_pool_week_resets(prev)
            new_resets = _agy_pool_week_resets(new)
            for pool_id, reset_at in prev_resets.items():
                if pool_id not in new_resets:
                    prev_map[pool_id] = reset_at
            if prev_map:
                merged["previous_week_reset_at_by_pool"] = prev_map
            return merged
        prev_week = next((w for w in (prev or {}).get("windows", []) if w.get("kind") == "week"), None)
        new_week = next((w for w in new.get("windows", []) if w.get("kind") == "week"), None)
        if prev_week and not new_week:
            merged["previous_week_reset_at"] = prev_week.get("reset_at")
        elif prev:
            merged["previous_week_reset_at"] = (prev or {}).get("previous_week_reset_at")
        return merged
    if prev and prev.get("observed_at"):
        kept = dict(prev)
        kept.update(status="failed", error=new.get("error"), attempted_at=new.get("attempted_at"))
        return kept
    return new


def collect(*, now: Optional[datetime] = None, read: Optional[dict[str, Callable[[], dict]]] = None,
            read_openrouter: Optional[Callable[[], dict]] = None,
            read_cheaper: Optional[Callable[[], dict]] = None,
            path: Optional[Path] = None,
            cfg: Optional[dict[str, Any]] = None) -> dict[str, Any]:
    """Read every subscription once, score, advance the latch and write the state file."""
    eff_cfg = _effective_cfg(cfg)
    path = path or data_dir() / "state.json"
    prev = load_state(path)
    read = read or readers.READERS
    subs: dict[str, Any] = {}
    for sub_id, fn in read.items():
        subs[sub_id] = _merge_reading((prev.get("subscriptions") or {}).get(sub_id), fn())
    orr = (read_openrouter or readers.read_openrouter)()
    if orr.get("status") != "ok" and (prev.get("openrouter") or {}).get("observed_at"):
        orr = {**prev["openrouter"], "status": "failed", "error": orr.get("error")}
    try:
        cheaper = (read_cheaper or readers.read_cheaper_inference)()
    except Exception as exc:  # the collector always writes state, even if a reader escapes
        cheaper = {"id": "cheaperinference", "status": "failed",
                   "attempted_at": datetime.now(UTC).isoformat(), "error": type(exc).__name__}
    if cheaper.get("status") != "ok" and (prev.get("cheaperinference") or {}).get("observed_at"):
        cheaper = {**prev["cheaperinference"], "status": "failed", "error": cheaper.get("error")}
    now = now or datetime.now(UTC)
    disabled = eff_cfg.get("disabled_subscriptions") or frozenset()
    scored_inputs: dict[str, dict[str, Any]] = {}
    for sub_id, reading in subs.items():
        if sub_id in disabled or sub_id in DISPLAY_ONLY:
            continue
        if sub_id == "agy":
            for pool_id, pool_reading in pace.agy_pool_readings(reading).items():
                if pool_id not in disabled:
                    scored_inputs[pool_id] = pool_reading
        else:
            scored_inputs[sub_id] = reading
    scores = {k: pace.assess(v, now, eff_cfg) for k, v in scored_inputs.items()}
    observed = {k: v.get("observed_at") for k, v in scored_inputs.items() if v.get("status") == "ok"}
    latch = pace.update_latch(prev.get("latch") or {}, scores, observed, eff_cfg)
    on_demand, od_reason = pace.update_on_demand(bool((prev.get("on_demand") or {}).get("active")), scores, eff_cfg)
    unavailable = sorted({"agy" if k.startswith("agy-") else k for k, s in scores.items() if not s["fresh"]})
    prev_warn = prev.get("warning") or {}
    warning = {"active": bool(unavailable), "subscriptions": unavailable,
               "since": prev_warn.get("since") if prev_warn.get("active") and unavailable else
               (now.isoformat() if unavailable else None)}
    transition = None
    if warning["active"] and not prev_warn.get("active"):
        transition = "usage data unavailable"
    elif prev_warn.get("active") and not warning["active"]:
        transition = "usage data back to normal"
    pick = None
    if on_demand:
        pick = _select_on_demand_pick(cheaper, orr)
        if pick is None and latch.get("incumbent"):
            t = SUBSCRIPTIONS.get(latch["incumbent"], {})
            pick = {"subscription": latch["incumbent"], "provider": t.get("provider"), "model": t.get("model")}
            on_demand = False
            od_reason = "pay-per-use unavailable; falling back to subscription"
    elif latch.get("incumbent"):
        t = SUBSCRIPTIONS.get(latch["incumbent"], {})
        pick = {"subscription": latch["incumbent"], "provider": t.get("provider"), "model": t.get("model")}
    state = {"schema": SCHEMA, "written_at": now.isoformat(), "subscriptions": subs, "scores": scores,
             "openrouter": orr, "cheaperinference": cheaper, "latch": latch, "pick": pick,
             "on_demand": {"active": on_demand, "reason": od_reason}, "warning": warning,
             "last_transition": transition or prev.get("last_transition")}
    _write_atomic(path, state)
    _append_history(path.parent / "history.jsonl", {
        "ts": now.isoformat(), "pick": (pick or {}).get("subscription"), "event": latch.get("event"),
        "on_demand": on_demand, "transition": transition,
        "slack": {k: s.get("slack") for k, s in scores.items()},
        "used": {k: s.get("used_percent") for k, s in scores.items()},
        "fresh": {k: s["fresh"] for k, s in scores.items()}})
    return state


def _append_history(path: Path, row: dict[str, Any]) -> None:
    try:
        if path.exists() and path.stat().st_size > HISTORY_MAX_BYTES:
            path.replace(path.with_suffix(".jsonl.1"))
        with open(path, "a") as fh:
            fh.write(json.dumps(row, sort_keys=True) + "\n")
        os.chmod(path, 0o600)
    except OSError:
        pass


# ---------------------------------------------------------------- rendering

def _fmt_reset(iso: Optional[str]) -> str:
    dt = pace.parse_ts(iso)
    if not dt:
        return "?"
    try:
        from zoneinfo import ZoneInfo
        dt = dt.astimezone(ZoneInfo("America/Chicago"))
    except Exception:
        pass
    return dt.strftime("%a %-I:%M %p")


def _remaining_percent(fraction: Any) -> Optional[float]:
    """Percent remaining. Rounding must not turn a positive fraction into zero."""
    if isinstance(fraction, bool) or not isinstance(fraction, (int, float)):
        return None
    # 2**1024 and larger cannot become a finite float. Reject them before conversion.
    if isinstance(fraction, int) and fraction.bit_length() > 1024:
        return None
    try:
        number = float(fraction)
    except OverflowError:
        return None
    if not math.isfinite(number):
        return None
    percent = number * 100.0
    if not math.isfinite(percent):
        return None
    if percent > 0.0 and round(percent, 6) == 0.0:
        return percent
    return round(percent, 6)


def agy_group_tag(name: str) -> str:
    """Compact chip tag for one model group. Argon is checked before Gemini."""
    low = name.casefold()
    if "argon" in low:
        return "Ar"
    if "claude" in low or "gpt" in low:
        return "CG"
    if "gemini" in low:
        return "G"
    parts = [part for part in re.split(r"[^A-Za-z0-9]+", name) if part]
    if len(parts) >= 2:
        return "".join(part[0] for part in parts[:3]).upper()
    if parts:
        return parts[0][:2]
    return "?"


def _window_word(window: Any) -> str:
    if window == "weekly":
        return "weekly"
    if window == "5h":
        return "5-hour"
    if isinstance(window, str) and window:
        return window
    return "window"


def format_remaining(percent: Any) -> str:
    if isinstance(percent, bool) or not isinstance(percent, (int, float)):
        return "–"
    number = float(percent)
    if not math.isfinite(number):
        return "–"
    if 0 < number < 1:
        return "<1%"
    return f"{round(number):.0f}%"


def _agy_bucket_card(bucket: dict[str, Any]) -> dict[str, Any]:
    reset_at = bucket.get("reset_at")
    return {"id": bucket.get("id"), "name": bucket.get("name"), "window": bucket.get("window"),
            "remaining_percent": _remaining_percent(bucket.get("remaining_fraction")),
            "reset_at": reset_at, "reset_label": _fmt_reset(reset_at) if reset_at else "?"}


def _agy_group_cards(sub: dict[str, Any]) -> list[dict[str, Any]]:
    out = []
    for group in sub.get("groups") or []:
        if not isinstance(group, dict) or not group.get("name"):
            continue
        buckets = [_agy_bucket_card(bucket) for bucket in group.get("buckets") or [] if isinstance(bucket, dict)]
        out.append({"name": group["name"], "tag": agy_group_tag(str(group["name"])), "buckets": buckets})
    return out


def _lowest_weekly(groups: list[dict[str, Any]], want_gemini: bool = False) -> Optional[dict[str, Any]]:
    """The weekly bucket the card speaks for: the Gemini pool when asked and present, else the lowest."""
    best: Optional[dict[str, Any]] = None
    for group in groups:
        gemini = "gemini" in str(group.get("name", "")).casefold() and "argon" not in str(group.get("name", "")).casefold()
        if want_gemini and not gemini:
            continue
        for bucket in group["buckets"]:
            if bucket.get("window") != "weekly":
                continue
            percent = bucket.get("remaining_percent")
            if percent is None:
                continue
            if best is None or percent < best["remaining_percent"]:
                best = {"group_name": group["name"], "tag": group["tag"], "window": "weekly",
                        "bucket_id": bucket.get("id"), "remaining_percent": percent,
                        "reset_at": bucket.get("reset_at"), "reset_label": bucket.get("reset_label")}
    return best


def _agy_summary(groups: list[dict[str, Any]]) -> Optional[dict[str, Any]]:
    """Alex runs Gemini (Neon) from this pool, so the chip speaks for it whenever it is published."""
    return _lowest_weekly(groups, want_gemini=True) or _lowest_weekly(groups)


def _agy_pace(summary: Optional[dict[str, Any]], now: datetime, *, reserve: float = 0.0) -> None:
    """Pace for the weekly pool behind the summary, in place."""
    if not summary:
        return
    percent = summary.get("remaining_percent")
    if percent is None:
        return
    reset = pace.parse_ts(summary.get("reset_at"))
    if reset is None:
        if float(percent) >= 100.0:
            summary["pace_delta"] = 0.0
            summary["pace_used_percent"] = 0.0
        return
    if reset <= now:
        return
    p = pace.window_pace(100.0 - float(percent), reset, now, period_s=pace.WEEK_S, reserve=reserve)
    summary["pace_delta"] = p["p_points"]
    summary["pace_used_percent"] = p["pace_used_percent"]


def _agy_fresh(sub: Optional[dict[str, Any]], now: datetime, cfg: dict[str, Any]) -> tuple[bool, str]:
    if not sub:
        return False, "no reading"
    observed = pace.parse_ts(sub.get("observed_at"))
    if observed is None:
        return False, "no reading"
    if sub.get("status") != "ok":
        return False, "reading failed"
    if (now - observed).total_seconds() > cfg["stale_after_s"]:
        return False, "reading stale"
    return True, ""


def agy_view(sub: Optional[dict[str, Any]], now: datetime, cfg: Optional[dict[str, Any]] = None, *,
             pick: Optional[dict[str, Any]] = None) -> dict[str, Any]:
    """Antigravity card covering both scored pools (Gemini and Claude/GPT) and any extra groups."""
    eff_cfg = _effective_cfg(cfg)
    disabled = eff_cfg.get("disabled_subscriptions") or frozenset()
    fresh, reason = _agy_fresh(sub, now, eff_cfg)
    groups = _agy_group_cards(sub) if fresh and sub else []
    pick_sub = (pick or {}).get("subscription") if isinstance(pick, dict) else None
    pool_scores: dict[str, dict[str, Any]] = {}
    if fresh and sub and "agy" not in disabled:
        for pid, pr in pace.agy_pool_readings(sub).items():
            if pid not in disabled:
                pool_scores[pid] = pace.assess(pr, now, eff_cfg)
    for group in groups:
        pool_id = pace.agy_group_pool_id(group)
        if pool_id and (pool_id in disabled or "agy" in disabled):
            group["pool_id"] = pool_id
            group["pace_delta"] = None
            group["pace_used_percent"] = None
            group["eligible"] = False
            group["reserve_only"] = False
            group["disabled"] = True
            group["picked"] = False
            group["reason"] = "disabled"
            continue
        ps = pool_scores.get(pool_id) if pool_id else None
        group["pool_id"] = pool_id
        group["pace_delta"] = ps.get("p_points") if ps else None
        group["pace_used_percent"] = ps.get("pace_used_percent") if ps else None
        group["eligible"] = ps["eligible"] if ps else None
        group["reserve_only"] = bool(ps.get("reserve_only")) if ps else False
        group["picked"] = bool(fresh and pool_id and pick_sub == pool_id)
        group["reason"] = ps.get("reason", "") if ps else ""
    active_groups = [] if ("agy" in disabled or not pool_scores) else [g for g in groups if not g.get("disabled")]
    scored_active_groups = [g for g in active_groups if g.get("pool_id")]
    summary = (
        _lowest_weekly(active_groups, want_gemini=True)
        or _lowest_weekly(scored_active_groups)
        or _lowest_weekly(active_groups)
    ) if active_groups else None
    summary_pool = None
    if summary:
        summary_group = next((g for g in active_groups if g.get("name") == summary.get("group_name")), None)
        summary_pool = summary_group.get("pool_id") if summary_group else None
        summary_reserve = float((eff_cfg.get("reserve") or {}).get(summary_pool, 0.0)) if summary_pool else 0.0
        _agy_pace(summary, now, reserve=summary_reserve)
    primary_pool = (
        summary_pool if summary_pool in pool_scores
        else ("agy-gemini" if "agy-gemini" in pool_scores else next(iter(pool_scores), None))
    )
    primary_score = pool_scores.get(primary_pool) if primary_pool else None
    primary_group = next((g for g in active_groups if g.get("pool_id") == primary_pool), None) if primary_pool else None
    primary_5h = next((b for b in (primary_group or {}).get("buckets") or [] if b.get("window") == "5h"), None)
    short_used = (
        round(100.0 - float(primary_5h["remaining_percent"]), 6)
        if primary_5h and isinstance(primary_5h.get("remaining_percent"), (int, float)) else None
    )
    eligible_pools = [ps for ps in pool_scores.values() if ps.get("eligible")]
    eligible = bool(eligible_pools) if fresh else False
    reserve_only = bool(eligible_pools and all(ps.get("reserve_only") for ps in eligible_pools)) if fresh else False
    picked_pool = pick_sub if fresh and pick_sub in ("agy-gemini", "agy-3p") else None
    picked = bool(picked_pool or (fresh and pick_sub == "agy"))
    card_reason = reason
    if fresh and not eligible:
        if "agy" in disabled or not pool_scores:
            card_reason = "disabled"
        else:
            card_reason = (primary_score or {}).get("reason") or next(
                (ps.get("reason") for ps in pool_scores.values() if ps.get("reason")), ""
            )
    elif fresh and reserve_only:
        card_reason = "in reserve"
    reset_at = primary_score.get("reset_at") if primary_score else None
    return {
        "id": "agy", "name": DISPLAY_NAMES["agy"], "plan": None, "display_only": False,
        "used_percent": primary_score.get("used_percent") if primary_score else None,
        "pace_delta": primary_score.get("p_points") if primary_score else None,
        "pace_used_percent": primary_score.get("pace_used_percent") if primary_score else None,
        "reset_at": reset_at, "reset_label": _fmt_reset(reset_at) if reset_at else None,
        "eligible": eligible, "reserve_only": reserve_only, "fresh": fresh, "reason": card_reason,
        "short_used_percent": short_used,
        "observed_at": sub.get("observed_at") if sub else None,
        "picked": picked, "picked_pool": picked_pool,
        "summary": summary, "groups": groups,
    }


def _render_agy(card: dict[str, Any]) -> list[str]:
    if not card.get("fresh") or not card.get("groups"):
        return [f"  Antigravity: {card.get('reason') or 'no reading'}"]
    lines = ["  Antigravity (separate model groups):"]
    for group in card["groups"]:
        meta_bits = []
        delta = group.get("pace_delta")
        if delta is not None:
            sign = "+" if delta > 0 else ""
            status = "over pace" if delta < 0 else "under pace"
            meta_bits.append(f"P: {sign}{delta:.0f}% ({status})")
        if group.get("eligible") is False and group.get("reason"):
            meta_bits.append(f"not eligible: {group['reason']}")
        elif group.get("reserve_only"):
            meta_bits.append(group.get("reason") or "in reserve")
        suffix = f" [{'; '.join(meta_bits)}]" if meta_bits else ""
        mark = "  <- current pick" if group.get("picked") else ""
        buckets = group.get("buckets") or []
        for idx, bucket in enumerate(buckets):
            tail = f"{suffix}{mark}" if idx == 0 else ""
            lines.append(f"    {group['name']} {_window_word(bucket.get('window'))}: "
                         f"{format_remaining(bucket.get('remaining_percent'))} remaining, "
                         f"resets {bucket.get('reset_label') or '?'}{tail}")
    summary = card.get("summary")
    if summary:
        lines.append(f"    Primary weekly: {summary['group_name']} ({summary['tag']}) "
                     f"{format_remaining(summary['remaining_percent'])} remaining. Other groups are separate.")
    elif card.get("reason") == "disabled":
        lines.append("    All Antigravity pools are disabled.")
    else:
        lines.append("    No weekly group reading. Other groups are separate.")
    return lines


def cards(state: dict[str, Any], now: Optional[datetime] = None,
          cfg: Optional[dict[str, Any]] = None) -> list[dict[str, Any]]:
    """Paced subscriptions first, then the Antigravity multi-pool card when state has readings."""
    eff_cfg = _effective_cfg(cfg)
    out = []
    for sub_id, s in (state.get("scores") or {}).items():
        if sub_id in DISPLAY_ONLY or sub_id == "agy" or sub_id.startswith("agy-"):
            continue
        meta = SUBSCRIPTIONS.get(sub_id, {"name": sub_id, "plan": ""})
        reading = (state.get("subscriptions") or {}).get(sub_id) or {}
        short = next((w for w in reading.get("windows", []) if w.get("kind") == "short"), None)
        # Alex's format "98%  P: -47%": the sign is headroom against pace (minus = over pace, red).
        delta = s.get("p_points")
        out.append({
            "id": sub_id, "name": meta["name"], "plan": meta.get("plan"), "used_percent": s.get("used_percent"),
            "pace_delta": delta, "pace_used_percent": s.get("pace_used_percent"), "reset_at": s.get("reset_at"),
            "reset_label": _fmt_reset(s.get("reset_at")), "eligible": s["eligible"],
            "reserve_only": bool(s.get("reserve_only")), "fresh": s["fresh"],
            "reason": s.get("reason") or ("in use" if (state.get("pick") or {}).get("subscription") == sub_id else "ok"),
            "short_used_percent": short.get("used_percent") if short else None,
            "observed_at": reading.get("observed_at"),
            "picked": (state.get("pick") or {}).get("subscription") == sub_id,
        })
    out.sort(key=lambda c: (c["pace_delta"] is None, c["pace_delta"] or 0))
    if "scores" in state or "subscriptions" in state:
        moment = now or datetime.now(UTC)
        out.append(agy_view((state.get("subscriptions") or {}).get("agy"), moment, eff_cfg,
                            pick=state.get("pick")))
    return out


def render_text(state: dict[str, Any], now: Optional[datetime] = None,
                cfg: Optional[dict[str, Any]] = None) -> str:
    if not state:
        return "Model routing: no usage collected yet (the collector runs every 15 minutes)."
    lines = ["Subscription usage (weekly), most over pace first:"]
    for c in cards(state, now, cfg=cfg):
        if c["id"] == "agy" or c.get("display_only"):
            lines.extend(_render_agy(c))
            continue
        if c["used_percent"] is None:
            lines.append(f"  {c['name']} {c['plan']}: no reading ({c['reason']})")
            continue
        sign = "+" if c["pace_delta"] > 0 else ""
        status = "over pace" if c["pace_delta"] < 0 else "under pace"
        short = f", 5-hour {c['short_used_percent']:.0f}%" if c["short_used_percent"] is not None else ""
        mark = "  <- current pick" if c["picked"] else ""
        note = ""
        if not c["eligible"]:
            note = " - not eligible: " + c["reason"]
        elif c.get("reserve_only"):
            note = " - " + (c.get("reason") or "in reserve")
        lines.append(f"  {c['name']} {c['plan']}: {c['used_percent']:.0f}%  P: {sign}{c['pace_delta']:.0f}% "
                     f"({status}{short}), resets {c['reset_label']}{note}{mark}")
    o = (state.get("openrouter") or {}).get("spend") or {}
    if o:
        lines.append(f"  OpenRouter (pay per use): ${o.get('today') or 0:.2f} today, ${o.get('week') or 0:.2f} this week, "
                     f"${o.get('month') or 0:.2f} this month; balance ${o.get('balance') or 0:.2f}")
    ci = state.get("cheaperinference") or {}
    if ci.get("status") == "ok":
        spend = ci.get("spend") or {}
        if spend:
            balance = spend.get("balance")
            tail = f"; available ${balance:.2f}" if isinstance(balance, (int, float)) else ""
            lines.append(f"  Cheaper Inference (pay per use): ${spend.get('today') or 0:.2f} today, "
                         f"${spend.get('week') or 0:.2f} this week, ${spend.get('month') or 0:.2f} this month{tail}")
        elif ci.get("spend_error"):
            lines.append(f"  Cheaper Inference (pay per use): spend unavailable ({ci['spend_error']})")
        if ci.get("models"):
            lines.append("    Model rates ($/M tokens in / out):")
            for row in ci["models"]:
                off = f", {row['discount']:.0f}% off list" if row.get("discount") else ""
                mark = "  <- current model" if ci.get("active_model") == row.get("id") else ""
                lines.append(f"      {row['id']}: ${row['input']:.4g} in / ${row['output']:.4g} out{off}{mark}")
    pick = state.get("pick")
    od = state.get("on_demand") or {}
    if od.get("active"):
        if pick:
            model_tail = f" ({pick['provider']} / {pick['model']})" if pick.get("model") else f" ({pick.get('provider')})"
            lines.append(f"Routing would use on-demand {_pick_label(pick)}{model_tail}: {od.get('reason')}.")
        else:
            detail = od.get("reason") or "no providers available"
            lines.append(f"Routing has no pick (on-demand unavailable: {detail}).")
    elif pick:
        lines.append(f"Routing would pick: {_pick_label(pick)} "
                     f"({pick['provider']} / {pick['model']}); latch: {(state.get('latch') or {}).get('event')}.")
    else:
        lines.append("Routing has no pick (no eligible subscription).")
    if (state.get("warning") or {}).get("active"):
        lines.append("Warning: usage data unavailable for " + ", ".join(state["warning"]["subscriptions"]) + ".")
    lines.append(f"Read at {_fmt_reset(state.get('written_at'))} Central. Advisory only: routing does not move work yet.")
    return "\n".join(lines)


def _usage_provider_key(provider: str, base_url: str) -> str:
    """Classify a session_model_usage route into the meter's icon key."""
    prov = (provider or "").strip().lower()
    url = (base_url or "").strip().lower()
    if "cheaperinference" in url or prov == "cheaperinference":
        return "cheaperinference"
    if prov == "openrouter" or "openrouter.ai" in url:
        return "openrouter"
    if "xai" in prov or "grok" in prov or "api.x.ai" in url:
        return "supergrok"
    if "codex" in prov or "openai" in prov or "chatgpt.com" in url:
        return "codex"
    if "agy" in prov or "antigravity" in prov or url.startswith("agy://"):
        return "agy"
    if "claude" in prov or "anthropic" in prov:
        return "claude"
    return "other"


def _nonneg_int(value: Any) -> int:
    if isinstance(value, bool) or value is None:
        return 0
    if isinstance(value, int):
        return max(0, value)
    if isinstance(value, float):
        return max(0, int(value)) if math.isfinite(value) else 0
    try:
        parsed = float(value)
    except (TypeError, ValueError, OverflowError):
        return 0
    return max(0, int(parsed)) if math.isfinite(parsed) else 0


def model_usage_24h(
    db_path: Optional[Path] = None,
    *,
    now: Optional[float] = None,
    limit: int = 6,
) -> dict[str, Any]:
    """Read-only 24-hour model usage from Hermes's existing state.db (no extra storage).

    Reads sessions started in the last 24 hours from ``session_model_usage`` (same
    window as ``/api/analytics/models?days=1``). Never raises: returns an empty result
    on any missing, locked, or incompatible database.
    """
    empty: dict[str, Any] = {
        "window_hours": 24,
        "scope": "new_sessions",
        "models": [],
        "totals": None,
    }
    conn: Optional[sqlite3.Connection] = None
    try:
        path = Path(db_path) if db_path is not None else _hermes_home() / "state.db"
        if not path.is_file():
            return empty
        cutoff = (time.time() if now is None else float(now)) - 86400.0
        uri = path.resolve().as_uri() + "?mode=ro"
        conn = sqlite3.connect(uri, uri=True, timeout=1.0)
        conn.execute("PRAGMA query_only = ON")
        conn.execute("PRAGMA busy_timeout = 1000")
        rows = conn.execute(
            """
            SELECT u.model,
                   COALESCE(u.billing_provider, ''),
                   COALESCE(u.billing_base_url, ''),
                   SUM(COALESCE(u.api_call_count, 0)),
                   SUM(COALESCE(u.input_tokens, 0)),
                   SUM(COALESCE(u.output_tokens, 0)),
                   SUM(COALESCE(u.cache_read_tokens, 0))
            FROM session_model_usage u
            JOIN sessions s ON s.id = u.session_id
            WHERE s.started_at >= ?
              AND u.model IS NOT NULL AND u.model != ''
            GROUP BY u.model, u.billing_provider, u.billing_base_url
            """,
            (cutoff,),
        ).fetchall()

        merged: dict[tuple[str, str], dict[str, Any]] = {}
        for model, provider, base_url, calls, inp, outp, cache_read in rows:
            name = str(model).strip()
            if not name:
                continue
            pkey = _usage_provider_key(str(provider), str(base_url))
            key = (name, pkey)
            entry = merged.get(key)
            if entry is None:
                entry = {
                    "model": name,
                    "provider": pkey,
                    "api_calls": 0,
                    "input_tokens": 0,
                    "output_tokens": 0,
                    "cache_read_tokens": 0,
                }
                merged[key] = entry
            entry["api_calls"] += _nonneg_int(calls)
            entry["input_tokens"] += _nonneg_int(inp)
            entry["output_tokens"] += _nonneg_int(outp)
            entry["cache_read_tokens"] += _nonneg_int(cache_read)

        items = [
            item for item in merged.values()
            if item["api_calls"] or item["input_tokens"] or item["output_tokens"] or item["cache_read_tokens"]
        ]
        items.sort(
            key=lambda r: (r["input_tokens"] + r["output_tokens"], r["api_calls"], r["cache_read_tokens"]),
            reverse=True,
        )
        totals = {
            "api_calls": sum(r["api_calls"] for r in items),
            "input_tokens": sum(r["input_tokens"] for r in items),
            "output_tokens": sum(r["output_tokens"] for r in items),
            "cache_read_tokens": sum(r["cache_read_tokens"] for r in items),
            "models": len(items),
        } if items else None
        return {
            "window_hours": 24,
            "scope": "new_sessions",
            "models": items[: max(1, int(limit))],
            "totals": totals,
        }
    except Exception:
        return empty
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
