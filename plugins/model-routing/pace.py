"""Pure quota pacing and fuel-gauge health. No I/O; every function takes ``now``.

Policy (Alex, 2026-12-13): the meter reports fuel, it never picks a model.
- slack = fraction left minus a straight line from 100% at window start to the reserve at reset.
- Exhausted, stale, failed or reset-pending readings carry no gauge value.
- A subscription inside its reserve (or configured reserve-only) reads ``manual``: not an error,
  just not part of automatic headroom.
- A short (5-hour) window is not paced: ``benched`` once less than ``short_window_min_left`` is left,
  ``hot`` once ``short_window_warn_left`` or less remains.
- Weekly pace is ``hot`` only when it runs at least ``hot_pace_delta`` percentage points ahead of
  pace (negative delta = over pace): a small normal dip is still ``ok``.
- Both Antigravity pools (Gemini Models and Claude/GPT models) are gauged independently, each on its
  own weekly pace and 5-hour window. Pool policy status (``pause``/``manual_only``) overlays the
  quota reading as ``paused``/``manual``.
"""
from __future__ import annotations

import math
from datetime import UTC, datetime, timedelta
from typing import Any, Callable, Optional

WEEK_S = 7 * 86400

_PAUSE_STATUSES = frozenset({"pause", "paused"})
_MANUAL_STATUSES = frozenset({"manual_only", "manual"})

DEFAULTS: dict[str, Any] = {
    "stale_after_s": 2 * 3600,
    "reset_grace_s": 12 * 3600,
    "short_window_min_left": 3.0,
    "short_window_warn_left": 15.0,
    "hot_pace_delta": -14.0,
    "reserve": {
        "claude": 0.05,
        "supergrok": 0.05,
        "codex": 0.0,
        "agy-gemini": 0.0,
        "agy-3p": 0.0,
    },
}


def parse_ts(value: Any) -> Optional[datetime]:
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=UTC)
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        dt = datetime.fromisoformat(value.strip())
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


def is_agy_gemini_group(group: Any) -> bool:
    if not isinstance(group, dict):
        return False
    low = str(group.get("name") or "").casefold()
    return "gemini" in low and "argon" not in low


def is_agy_3p_group(group: Any) -> bool:
    if not isinstance(group, dict):
        return False
    low = str(group.get("name") or "").casefold()
    if "claude" in low or "gpt" in low:
        return True
    for bucket in group.get("buckets") or []:
        if isinstance(bucket, dict) and str(bucket.get("id") or "").casefold().startswith("3p-"):
            return True
    return False


AGY_POOLS: tuple[tuple[str, Callable[[Any], bool]], ...] = (
    ("agy-gemini", is_agy_gemini_group),
    ("agy-3p", is_agy_3p_group),
)


def agy_group_pool_id(group: Any) -> Optional[str]:
    for pool_id, matcher in AGY_POOLS:
        if matcher(group):
            return pool_id
    return None


def _agy_used_percent(fraction: Any) -> Optional[float]:
    """Convert a remaining fraction in [0, 1] to used percent without treating tiny >0 as exhausted."""
    if isinstance(fraction, bool) or not isinstance(fraction, (int, float)):
        return None
    if isinstance(fraction, int) and fraction.bit_length() > 1024:
        return None
    try:
        number = float(fraction)
    except OverflowError:
        return None
    if not math.isfinite(number) or number < 0.0 or number > 1.0:
        return None
    if number == 0.0:
        return 100.0
    if number >= 1.0:
        return 0.0
    used = round((1.0 - number) * 100.0, 6)
    return 99.999999 if used >= 100.0 else used


def _agy_group_windows(group: Optional[dict[str, Any]]) -> list[dict[str, Any]]:
    if not isinstance(group, dict):
        return []
    windows: list[dict[str, Any]] = []
    for bucket in group.get("buckets") or []:
        if not isinstance(bucket, dict):
            continue
        used = _agy_used_percent(bucket.get("remaining_fraction"))
        if used is None:
            continue
        window = bucket.get("window")
        if window == "weekly":
            windows.append({
                "kind": "week",
                "label": bucket.get("name") or "Weekly",
                "used_percent": used,
                "reset_at": bucket.get("reset_at"),
                "allow_missing_reset_if_unused": True,
            })
        elif window == "5h":
            windows.append({
                "kind": "short",
                "label": bucket.get("name") or "5-hour",
                "used_percent": used,
                "reset_at": bucket.get("reset_at"),
            })
    return windows


def agy_pool_readings(sub: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Split one Antigravity reading into independent pool readings for Gemini and Claude/GPT."""
    groups = sub.get("groups") if isinstance(sub.get("groups"), list) else []
    prev_resets = sub.get("previous_week_reset_at_by_pool") or {}
    out: dict[str, dict[str, Any]] = {}
    for pool_id, matcher in AGY_POOLS:
        matched = next((g for g in groups if matcher(g)), None)
        out[pool_id] = {
            "id": pool_id,
            "status": sub.get("status"),
            "observed_at": sub.get("observed_at"),
            "error": sub.get("error"),
            "previous_week_reset_at": prev_resets.get(pool_id) or sub.get("previous_week_reset_at"),
            "windows": _agy_group_windows(matched),
        }
    return out


def remaining_percent(fraction: Any) -> Optional[float]:
    """Remaining percent in [0, 100] from a quota fraction.

    Rounding must not turn a tiny positive fraction into zero; an unknown or
    invalid fraction stays ``None`` and never becomes ``0``.
    """
    if isinstance(fraction, bool) or not isinstance(fraction, (int, float)):
        return None
    if isinstance(fraction, int) and fraction.bit_length() > 1024:
        return None
    try:
        number = float(fraction)
    except OverflowError:
        return None
    if not math.isfinite(number) or number < 0.0 or number > 1.0:
        return None
    percent = number * 100.0
    if not math.isfinite(percent):
        return None
    if percent > 0.0 and round(percent, 6) == 0.0:
        return percent
    return round(percent, 6)


def agy_group_windows(group: Optional[dict[str, Any]]) -> list[dict[str, Any]]:
    """Public wrapper for one Antigravity group's normalized window reading."""
    return _agy_group_windows(group)


def window_pace(used_percent: float, reset_at: datetime, now: datetime, *, period_s: int = WEEK_S,
                reserve: float = 0.0) -> dict[str, float]:
    """Slack and pace numbers for one window. ``p_points`` is slack in percentage points
    (positive = headroom, shown green; negative = over pace, shown red)."""
    start = reset_at - timedelta(seconds=period_s)
    elapsed = (now - start).total_seconds() / period_s
    u = min(1.0, max(0.0, elapsed))
    line = (1.0 - u) + u * reserve
    remaining = 1.0 - used_percent / 100.0
    slack = remaining - line
    return {
        "elapsed": round(u, 4) or 0.0,
        "pace_used_percent": round(100.0 * (1.0 - line), 1) or 0.0,
        "slack": round(slack, 4) or 0.0,
        "p_points": round(100.0 * slack, 1) or 0.0,
    }


def assess(sub: dict[str, Any], now: datetime, cfg: dict[str, Any]) -> dict[str, Any]:
    """Score one subscription reading. Returns eligibility, reason and pace numbers."""
    name = sub["id"]
    reserve_map = cfg.get("reserve") or {}
    reserve = float(reserve_map.get(name, 0.0))
    out: dict[str, Any] = {"id": name, "eligible": False, "reserve_only": False, "slack": None,
                           "fresh": False, "reason": "", "short_left_percent": None}
    observed = parse_ts(sub.get("observed_at"))
    if sub.get("status") != "ok" or observed is None:
        out["reason"] = "no reading" if observed is None else f"reading failed ({sub.get('error') or 'unknown'})"
        if observed is None:
            return out
    age = (now - observed).total_seconds()
    out["age_s"] = int(age)
    if age > cfg["stale_after_s"]:
        out["reason"] = out["reason"] or "reading stale"
        return out
    out["fresh"] = sub.get("status") == "ok"
    if not out["fresh"]:
        return out
    week = next((w for w in sub.get("windows", []) if w.get("kind") == "week"), None)
    week_reset = parse_ts(week.get("reset_at")) if week else None
    if week is None or week.get("used_percent") is None:
        prev_reset = parse_ts(sub.get("previous_week_reset_at"))
        if prev_reset and timedelta(0) <= now - prev_reset <= timedelta(seconds=cfg["reset_grace_s"]):
            out["reason"] = "new week not published yet"
        else:
            out["reason"] = "no weekly window"
        return out
    used = float(week["used_percent"])
    if week_reset is None:
        if used == 0.0 and week.get("allow_missing_reset_if_unused"):
            out.update(elapsed=0.0, pace_used_percent=0.0, slack=0.0, p_points=0.0)
            out["used_percent"] = 0.0
            out["reset_at"] = None
        else:
            prev_reset = parse_ts(sub.get("previous_week_reset_at"))
            if prev_reset and timedelta(0) <= now - prev_reset <= timedelta(seconds=cfg["reset_grace_s"]):
                out["reason"] = "new week not published yet"
            else:
                out["reason"] = "no weekly window"
            return out
    elif week_reset <= now:
        out["reason"] = "new week not published yet"
        return out
    else:
        out.update(window_pace(used, week_reset, now, period_s=int(week.get("period_s") or WEEK_S), reserve=reserve))
        out["used_percent"] = used
        out["reset_at"] = week_reset.isoformat()
    if used >= 100.0:
        out["reason"] = "weekly limit reached"
        return out
    for w in sub.get("windows", []):
        if w.get("kind") != "short" or w.get("used_percent") is None:
            continue
        reset = parse_ts(w.get("reset_at"))
        if reset is not None and reset <= now:
            continue  # an expired 5-hour bucket says nothing about the running window
        left = 100.0 - float(w["used_percent"])
        out["short_left_percent"] = left if out["short_left_percent"] is None else min(out["short_left_percent"], left)
        if left < cfg["short_window_min_left"]:
            out["reason"] = f"{w.get('label', 'short window')} nearly empty ({left:.0f}% left)"
            out["benched_until"] = reset.isoformat() if reset else None
            return out
    forced_reserve = set(cfg.get("reserve_only") or ())
    if 100.0 - used <= 100.0 * reserve or name in forced_reserve:
        out["reserve_only"] = True
        out["reason"] = "in reserve"
    out["eligible"] = True
    return out


def _number(value: Any, default: float) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return default
    return number if math.isfinite(number) else default


def pool_health(score: Optional[dict[str, Any]], *, policy_status: Optional[str] = None,
                cfg: Optional[dict[str, Any]] = None) -> str:
    """One fuel-gauge label for a scored pool. Pure: it only reads ``score`` and ``cfg``.

    ``ok`` is the normal state even at a small negative pace; ``hot`` needs a real lead on pace
    (``<= hot_pace_delta`` percentage points) or a nearly empty 5-hour window. Policy status that
    takes a pool out of automatic use wins over the quota reading, so a paused pool is never
    reported as usable fuel.
    """
    eff = cfg or DEFAULTS
    hot_pace = _number(eff.get("hot_pace_delta"), -14.0)
    short_warn = _number(eff.get("short_window_warn_left"), 15.0)
    short_min = _number(eff.get("short_window_min_left"), 3.0)
    status = str(policy_status or "").strip().casefold().replace("-", "_")
    if isinstance(score, dict) and score.get("disabled"):
        return "disabled"
    if status in _PAUSE_STATUSES:
        return "paused"
    if status in _MANUAL_STATUSES:
        return "manual"
    if status and status not in {"normal", "substitute"}:
        return "paused"
    if not isinstance(score, dict):
        return "error"
    if score.get("reserve_only"):
        return "manual"
    if not score.get("fresh"):
        reason = str(score.get("reason") or "")
        return "stale" if "stale" in reason else "error"
    used = score.get("used_percent")
    if isinstance(used, (int, float)) and not isinstance(used, bool) and used >= 100.0:
        return "exhausted"
    short_left = score.get("short_left_percent")
    if isinstance(short_left, (int, float)) and not isinstance(short_left, bool):
        if short_left < short_min:
            return "benched"
    points = score.get("p_points")
    if isinstance(points, (int, float)) and not isinstance(points, bool) and points <= hot_pace:
        return "hot"
    if isinstance(short_left, (int, float)) and not isinstance(short_left, bool) and short_left <= short_warn:
        return "hot"
    if used is None and points is None:
        return "error"
    return "ok"
