"""Pure pace, eligibility, latch and on-demand logic. No I/O; every function takes ``now``.

Policy (Alex, 2026-10-24 .. 2026-12-12):
- slack = fraction left minus a straight line from 100% at window start to the reserve at reset.
- Exhausted, stale, failed or reset-pending readings are never eligible.
- A subscription inside its reserve (or configured reserve-only) is never preferred over positive-pace
  big subscriptions or on-demand Cheaper Inference unless nothing else is available.
- A short (5-hour) window is not paced; it is benched once less than ``short_window_min_left`` is left.
- Both Antigravity pools (Gemini Models and Claude/GPT models) are scored independently with their own
  weekly pace and 5-hour benching.
- Big subscriptions are used whenever any eligible non-reserve pool has non-negative pace (>= 0).
  The latch moves between positive-pace pools only when a challenger leads by ``latch_lead`` on
  ``latch_samples`` consecutive fresh samples; a negative-pace or ineligible incumbent drops at once.
- On-demand (Cheaper Inference DeepSeek, falling back to OpenRouter) activates immediately when every
  eligible non-reserve big subscription is at negative pace (< 0) or none are eligible, and ends as
  soon as any eligible non-reserve pool recovers to >= 0 pace.
"""
from __future__ import annotations

import math
from datetime import UTC, datetime, timedelta
from typing import Any, Callable, Optional

WEEK_S = 7 * 86400

DEFAULTS: dict[str, Any] = {
    "stale_after_s": 2 * 3600,
    "reset_grace_s": 12 * 3600,
    "latch_lead": 0.10,
    "latch_samples": 2,
    "on_demand_enter": 0.0,
    "on_demand_exit": 0.0,
    "short_window_min_left": 3.0,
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
                           "fresh": False, "reason": ""}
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
        left = 100.0 - float(w["used_percent"])
        if left < cfg["short_window_min_left"] and (reset is None or reset > now):
            out["reason"] = f"{w.get('label', 'short window')} nearly empty ({left:.0f}% left)"
            out["benched_until"] = reset.isoformat() if reset else None
            return out
    forced_reserve = set(cfg.get("reserve_only") or ())
    if 100.0 - used <= 100.0 * reserve or name in forced_reserve:
        out["reserve_only"] = True
        out["reason"] = "in reserve"
    out["eligible"] = True
    return out


def update_latch(prev: dict[str, Any], scores: dict[str, dict[str, Any]], observed: dict[str, str],
                 cfg: dict[str, Any]) -> dict[str, Any]:
    """Advance the latch by one collector sample. ``observed`` maps id -> observed_at of this sample."""
    latch = {"incumbent": prev.get("incumbent"), "challenger": prev.get("challenger"),
             "streak": int(prev.get("streak") or 0), "seen": dict(prev.get("seen") or {}),
             "event": "held"}
    positive_floor = float(cfg.get("on_demand_exit", 0.0))
    positive = {
        k: s for k, s in scores.items()
        if s.get("eligible") and not s.get("reserve_only") and s.get("slack") is not None
        and s["slack"] >= positive_floor
    }
    if positive:
        eligible = positive
    else:
        eligible = {
            k: s for k, s in scores.items()
            if s.get("eligible") and not s.get("reserve_only") and s.get("slack") is not None
        }
        if not eligible:
            eligible = {k: s for k, s in scores.items() if s.get("eligible") and s.get("slack") is not None}
    if not eligible:
        latch.update(incumbent=None, challenger=None, streak=0, event="none eligible")
        latch["seen"].update(observed)
        return latch
    best = max(eligible, key=lambda k: eligible[k]["slack"])
    inc = latch["incumbent"]
    if inc not in eligible:
        inc_score = scores.get(inc) if inc else None
        if inc is None:
            event = "first pick"
        elif positive and inc_score and inc_score.get("eligible") and not inc_score.get("reserve_only"):
            event = f"{inc} over pace"
        else:
            event = f"{inc} not eligible"
        latch.update(incumbent=best, challenger=None, streak=0, event=event)
    elif best != inc:
        lead = eligible[best]["slack"] - eligible[inc]["slack"]
        fresh = all(observed.get(k) and observed.get(k) != latch["seen"].get(k) for k in (best, inc))
        if lead + 1e-9 < cfg["latch_lead"]:
            latch.update(challenger=None, streak=0)
        elif fresh:
            latch["streak"] = latch["streak"] + 1 if latch["challenger"] == best else 1
            latch["challenger"] = best
            if latch["streak"] >= cfg["latch_samples"]:
                latch.update(incumbent=best, challenger=None, streak=0, event=f"moved from {inc}")
            else:
                latch["event"] = f"{best} leads by {lead:.2f} ({latch['streak']}/{cfg['latch_samples']})"
    else:
        latch.update(challenger=None, streak=0)
    latch["seen"].update(observed)
    return latch


def update_on_demand(active: bool, scores: dict[str, dict[str, Any]], cfg: dict[str, Any]) -> tuple[bool, str]:
    """Return (on_demand, reason).

    Big subscriptions are preferred whenever any eligible non-reserve pool has non-negative pace.
    Failed, stale, disabled, benched or reserve-only subscriptions never block switching to
    on-demand when every remaining eligible pool is over pace (or none are eligible).
    """
    eligible = [
        s for s in scores.values()
        if s.get("fresh", True) and s.get("eligible") and not s.get("reserve_only") and s.get("slack") is not None
    ]
    if not eligible:
        return True, "no eligible subscriptions"
    if active:
        if any(s["slack"] >= cfg["on_demand_exit"] for s in eligible):
            return False, "a subscription is back on pace"
        return True, "all eligible subscriptions still over pace"
    if all(s["slack"] < cfg["on_demand_enter"] for s in eligible):
        return True, "all eligible subscriptions are over pace"
    return False, ""
