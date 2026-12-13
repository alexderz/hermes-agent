"""Fuel-gauge unit tests: pace, health, the collector, cards and rendering.

Pure: fake readers, a disposable Hermes home and temp state. The meter never picks a model.
Run: python3 -m unittest discover -s plugins/model-routing/tests (from the repo root).
"""
import contextlib
import json
import sys
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import core
import pace
import policy
import readers

NOW = datetime(2026, 11, 8, 18, 0, tzinfo=UTC)
CFG = dict(pace.DEFAULTS)

POLICY_TEXT = """\
version: 1
roles:
  owner:
    provider: hermes-agy
    model: gemini-4-neon
    pool: agy-gemini
  builder:
    provider: custom:cheaperinference
    model: deepseek-v4.1-flash-1017
    pool: cheaperinference
pools:
  agy-gemini:
    status: normal
    substitute:
      provider: hermes-agy
      model: claude-opus-5-5
  agy-3p:
    status: manual_only
  cheaperinference:
    status: normal
  codex:
    status: manual_only
"""


@contextlib.contextmanager
def isolated_home(path):
    from hermes_constants import reset_hermes_home_override, set_hermes_home_override
    token = set_hermes_home_override(Path(path))
    try:
        yield
    finally:
        reset_hermes_home_override(token)


class IsolatedHomeTests(unittest.TestCase):
    """Every collector/card/render test runs against an empty home, never a host policy file."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.home = Path(self._tmp.name)
        ctx = isolated_home(self.home)
        ctx.__enter__()
        self.addCleanup(ctx.__exit__, None, None, None)


def offline_cheaper():
    return {"id": "cheaperinference", "status": "failed", "error": "offline"}


def reading(sub_id, used, reset_in_h, *, short=None, status="ok", age_s=60):
    windows = [{"kind": "week", "label": "Week", "used_percent": used,
                "reset_at": (NOW + timedelta(hours=reset_in_h)).isoformat()}]
    if short is not None:
        windows.append({"kind": "short", "label": "Current session", "used_percent": short,
                        "reset_at": (NOW + timedelta(hours=2)).isoformat()})
    return {"id": sub_id, "status": status, "observed_at": (NOW - timedelta(seconds=age_s)).isoformat(),
            "windows": windows}


def agy_reading(now, *, gemini_rem=0.39, gemini_reset_h=3.6, gemini_5h=0.82,
                p3_rem=0.50, p3_reset_h=166.0, p3_5h=0.0, p3_5h_reset_h=3.0,
                gemini_reset_at_override=False):
    g_reset = None if gemini_reset_at_override else (now + timedelta(hours=gemini_reset_h)).isoformat()
    return {
        "id": "agy",
        "status": "ok",
        "observed_at": now.isoformat(),
        "groups": [
            {
                "name": "Gemini Models",
                "buckets": [
                    {"id": "gemini-weekly", "name": "Weekly Limit Remaining", "window": "weekly",
                     "remaining_fraction": gemini_rem, "reset_at": g_reset},
                    {"id": "gemini-5h", "name": "Five Hour Limit Remaining", "window": "5h",
                     "remaining_fraction": gemini_5h, "reset_at": (now + timedelta(hours=1)).isoformat()},
                ],
            },
            {
                "name": "Claude and GPT models",
                "buckets": [
                    {"id": "3p-weekly", "name": "Weekly Limit Remaining", "window": "weekly",
                     "remaining_fraction": p3_rem, "reset_at": (now + timedelta(hours=p3_reset_h)).isoformat()},
                    {"id": "3p-5h", "name": "Five Hour Limit Remaining", "window": "5h",
                     "remaining_fraction": p3_5h, "reset_at": (now + timedelta(hours=p3_5h_reset_h)).isoformat()},
                ],
            },
        ],
    }


def ok_cheaper(active_model="deepseek-v4.1-flash-1017"):
    return {
        "id": "cheaperinference",
        "status": "ok",
        "observed_at": NOW.isoformat(),
        "spend": {"today": 0.77, "week": 21.15, "month": 41.02, "balance": 57.03},
        "active_model": active_model,
        "models": [
            {"id": "deepseek-v4.1-flash-1017", "provider": "DeepSeek", "input": 0.026, "output": 0.099,
             "discount": 53.6, "free": False},
            {"id": "deepseek-v4.1-flash-1017-fast", "provider": "DeepSeek", "input": 0.51, "output": 2.04,
             "discount": 15.0, "free": False},
        ],
    }


def ok_openrouter():
    return {"id": "openrouter", "status": "ok", "observed_at": NOW.isoformat(),
            "spend": {"today": 0.02, "week": 0.27, "month": 35.99, "balance": 91.56}}


def failed_openrouter():
    return {"id": "openrouter", "status": "failed", "error": "offline"}


class PaceTests(unittest.TestCase):
    def test_slack_halfway(self):
        # Halfway through the week, 30% used, reserve 0: line is 0.5 left, 0.7 left -> slack +0.20.
        p = pace.window_pace(30, NOW + timedelta(days=3.5), NOW, reserve=0.0)
        self.assertAlmostEqual(p["slack"], 0.20, places=3)
        self.assertAlmostEqual(p["pace_used_percent"], 50.0, places=1)

    def test_reserve_moves_line(self):
        p = pace.window_pace(50, NOW + timedelta(days=3.5), NOW, reserve=0.05)
        self.assertAlmostEqual(p["slack"], 0.5 - 0.525, places=3)

    def test_exhausted_never_eligible(self):
        s = pace.assess(reading("codex", 100, 30), NOW, CFG)
        self.assertFalse(s["eligible"])
        self.assertEqual(s["reason"], "weekly limit reached")

    def test_stale_not_eligible(self):
        s = pace.assess(reading("claude", 10, 30, age_s=3 * 3600), NOW, CFG)
        self.assertFalse(s["eligible"])
        self.assertFalse(s["fresh"])

    def test_short_window_bench_at_3_percent(self):
        self.assertFalse(pace.assess(reading("claude", 10, 30, short=98), NOW, CFG)["eligible"])
        self.assertTrue(pace.assess(reading("claude", 10, 30, short=96), NOW, CFG)["eligible"])

    def test_short_window_left_is_recorded(self):
        s = pace.assess(reading("claude", 10, 30, short=85), NOW, CFG)
        self.assertAlmostEqual(s["short_left_percent"], 15.0)

    def test_expired_short_window_is_ignored(self):
        sample = reading("claude", 10, 30, short=99.5)
        sample["windows"][1]["reset_at"] = (NOW - timedelta(hours=1)).isoformat()
        score = pace.assess(sample, NOW, CFG)
        self.assertTrue(score["eligible"])
        self.assertIsNone(score["short_left_percent"])
        self.assertNotIn("nearly empty", score["reason"])
        self.assertEqual(pace.pool_health(score, cfg=CFG), "ok")

    def test_reset_passed_is_pending(self):
        s = pace.assess(reading("codex", 10, -1), NOW, CFG)
        self.assertFalse(s["eligible"])
        self.assertEqual(s["reason"], "new week not published yet")


class PoolHealthTests(unittest.TestCase):
    def health(self, used=40, reset_h=84, *, short=None, cfg=None):
        score = pace.assess(reading("codex", used, reset_h, short=short), NOW, cfg or CFG)
        return pace.pool_health(score, cfg=cfg or CFG)

    def test_small_negative_pace_is_ok(self):
        self.assertAlmostEqual(pace.assess(reading("codex", 52, 84), NOW, CFG)["p_points"], -2.0)
        self.assertEqual(self.health(52), "ok")

    def test_thirteen_point_nine_over_pace_is_still_ok(self):
        self.assertEqual(self.health(63.9), "ok")

    def test_fourteen_points_over_pace_is_hot(self):
        self.assertAlmostEqual(pace.assess(reading("codex", 64, 84), NOW, CFG)["p_points"], -14.0)
        self.assertEqual(self.health(64), "hot")

    def test_five_hour_window_fifteen_left_is_hot(self):
        self.assertEqual(self.health(40, short=85), "hot")

    def test_five_hour_window_sixteen_left_is_ok(self):
        self.assertEqual(self.health(40, short=84), "ok")

    def test_five_hour_window_under_three_left_is_benched(self):
        self.assertEqual(self.health(40, short=97.5), "benched")

    def test_exhausted_is_exhausted(self):
        self.assertEqual(self.health(100), "exhausted")

    def test_failed_and_stale_readings(self):
        failed = pace.assess(reading("codex", 10, 84, status="failed"), NOW, CFG)
        self.assertEqual(pace.pool_health(failed, cfg=CFG), "error")
        stale = pace.assess(reading("codex", 10, 84, age_s=3 * 3600), NOW, CFG)
        self.assertEqual(pace.pool_health(stale, cfg=CFG), "stale")

    def test_reserve_only_reads_manual(self):
        score = pace.assess(reading("claude", 99, 2), NOW, CFG)
        self.assertTrue(score["reserve_only"])
        self.assertEqual(pace.pool_health(score, cfg=CFG), "manual")

    def test_policy_overlays_win(self):
        score = pace.assess(reading("codex", 10, 84), NOW, CFG)
        self.assertEqual(pace.pool_health(score, policy_status="pause", cfg=CFG), "paused")
        self.assertEqual(pace.pool_health(score, policy_status="manual_only", cfg=CFG), "manual")
        self.assertEqual(pace.pool_health(score, policy_status="mystery", cfg=CFG), "paused")
        self.assertEqual(pace.pool_health(score, policy_status="normal", cfg=CFG), "ok")
        self.assertEqual(pace.pool_health(score, policy_status="substitute", cfg=CFG), "ok")

    def test_disabled_flag_wins(self):
        self.assertEqual(pace.pool_health({"disabled": True, "fresh": True}, cfg=CFG), "disabled")

    def test_thresholds_are_configurable(self):
        cfg = dict(pace.DEFAULTS, hot_pace_delta=-5.0)
        self.assertEqual(pace.pool_health(pace.assess(reading("codex", 52, 84), NOW, cfg), cfg=cfg), "ok")
        self.assertEqual(pace.pool_health(pace.assess(reading("codex", 55, 84), NOW, cfg), cfg=cfg), "hot")


class CollectFuelGaugeTests(IsolatedHomeTests):
    def test_collect_has_no_pick_and_attaches_health_and_policy(self):
        self.home.joinpath("model-policy.yaml").write_text(POLICY_TEXT, encoding="utf-8")
        subs = {
            "claude": lambda: {"id": "claude", "status": "failed", "error": "down"},
            "codex": lambda: reading("codex", 64, 84),          # -14 pp, but policy says manual-only
            "supergrok": lambda: reading("supergrok", 52, 84),  # -2 pp: ok
            "agy": lambda: agy_reading(NOW, gemini_rem=0.80, gemini_reset_h=84, gemini_5h=0.90,
                                       p3_rem=0.60, p3_reset_h=84, p3_5h=0.90),
        }
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "state.json"
            state = core.collect(now=NOW, read=subs, read_openrouter=ok_openrouter,
                                 read_cheaper=ok_cheaper, path=path, cfg={})
            self.assertIsNone(state["pick"])
            self.assertEqual(state["on_demand"], {"active": False, "reason": "fuel-gauge mode"})
            self.assertEqual(state["scores"]["supergrok"]["health"], "ok")
            self.assertEqual(state["scores"]["codex"]["health"], "manual")
            self.assertEqual(state["scores"]["codex"]["policy_status"], "manual_only")
            self.assertEqual(state["scores"]["agy-gemini"]["health"], "ok")
            self.assertEqual(state["scores"]["agy-3p"]["health"], "manual")
            self.assertNotIn("latch", state)
            self.assertEqual(state["policy"]["pools"]["agy-3p"]["status"], "manual_only")
            rows = (Path(tmp) / "history.jsonl").read_text().splitlines()
            row = json.loads(rows[-1])
            self.assertEqual(row["health"]["supergrok"], "ok")
            self.assertNotIn("pick", row)

    def test_hot_and_benched_labels_drive_the_text_view(self):
        subs = {
            "codex": lambda: reading("codex", 52, 84),
            "supergrok": lambda: reading("supergrok", 64, 84),
            "agy": lambda: agy_reading(NOW, gemini_rem=0.80, gemini_reset_h=84, gemini_5h=0.02,
                                       p3_rem=0.90, p3_reset_h=84, p3_5h=0.90),
        }
        with tempfile.TemporaryDirectory() as tmp:
            state = core.collect(now=NOW, read=subs, read_openrouter=ok_openrouter,
                                 read_cheaper=ok_cheaper, path=Path(tmp) / "state.json", cfg={})
            text = core.render_text(state, now=NOW, cfg={})
        self.assertEqual(state["scores"]["codex"]["health"], "ok")
        self.assertEqual(state["scores"]["supergrok"]["health"], "hot")
        self.assertEqual(state["scores"]["agy-gemini"]["health"], "benched")
        self.assertEqual(state["scores"]["agy-3p"]["health"], "ok")
        self.assertIn("[ok]", text)
        self.assertIn("[hot]", text)
        self.assertIn("[benched]", text)
        self.assertNotIn("Routing would pick", text)
        self.assertNotIn("Routing would use on-demand", text)
        self.assertNotIn("<- current pick", text)
        self.assertNotIn("<- current model", text)

    def test_policy_pause_and_manual_only_overlay_the_gauge(self):
        text = POLICY_TEXT.replace("  agy-gemini:\n    status: normal", "  agy-gemini:\n    status: pause")
        self.home.joinpath("model-policy.yaml").write_text(text, encoding="utf-8")
        subs = {"agy": lambda: agy_reading(NOW, gemini_rem=0.80, gemini_reset_h=84, gemini_5h=0.90,
                                           p3_rem=0.90, p3_reset_h=84, p3_5h=0.90)}
        with tempfile.TemporaryDirectory() as tmp:
            state = core.collect(now=NOW, read=subs, read_openrouter=ok_openrouter,
                                 read_cheaper=ok_cheaper, path=Path(tmp) / "state.json", cfg={})
            text = core.render_text(state, now=NOW, cfg={})
        self.assertEqual(state["scores"]["agy-gemini"]["health"], "paused")
        self.assertEqual(state["scores"]["agy-gemini"]["policy_status"], "pause")
        self.assertEqual(state["scores"]["agy-3p"]["health"], "manual")
        self.assertIn("Role policy", text)
        self.assertIn("agy-gemini pause", text)
        self.assertIn("builder -> custom:cheaperinference / deepseek-v4.1-flash-1017", text)

    def test_failed_read_keeps_last_good_and_warns(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "state.json"
            ok = {"claude": lambda: reading("claude", 16, 127), "codex": lambda: reading("codex", 10, 100)}
            orr = lambda: {"id": "openrouter", "status": "ok", "observed_at": NOW.isoformat(), "spend": {"today": 0.0}}
            st = core.collect(now=NOW, read=ok, read_openrouter=orr, read_cheaper=offline_cheaper, path=path, cfg={})
            self.assertFalse(st["warning"]["active"])
            self.assertEqual(oct(path.stat().st_mode & 0o777), "0o600")
            failing = dict(ok, codex=lambda: {"id": "codex", "status": "failed", "error": "HTTP 401"})
            st2 = core.collect(now=NOW + timedelta(minutes=15), read=failing, read_openrouter=orr,
                               read_cheaper=offline_cheaper, path=path, cfg={})
        self.assertEqual(st2["subscriptions"]["codex"]["status"], "failed")
        self.assertIn("observed_at", st2["subscriptions"]["codex"])
        self.assertTrue(st2["warning"]["active"])
        self.assertEqual(st2["last_transition"], "usage data unavailable")
        text = core.render_text(st2, cfg={})
        self.assertIn("Warning", text)


class CardTests(IsolatedHomeTests):
    def test_cards_carry_health_and_never_a_pick(self):
        scores = {"claude": pace.assess(reading("claude", 10, 84), NOW, CFG),
                  "codex": pace.assess(reading("codex", 98, 84), NOW, CFG)}
        cs = core.cards({"scores": scores, "subscriptions": {}}, now=NOW, cfg={})
        self.assertEqual(cs[0]["id"], "codex")
        self.assertLess(cs[0]["pace_delta"], 0)
        self.assertEqual(cs[0]["health"], "hot")
        self.assertEqual(cs[1]["health"], "ok")
        self.assertTrue(all(card["picked"] is False for card in cs))
        self.assertTrue(all("policy_status" in card for card in cs))

    def test_antigravity_pools_gauge_independently(self):
        state = {
            "written_at": NOW.isoformat(),
            "scores": {},
            "subscriptions": {"agy": agy_reading(NOW, gemini_rem=0.30, gemini_reset_h=84, gemini_5h=0.90,
                                                 p3_rem=0.90, p3_reset_h=84, p3_5h=0.90)},
        }
        card = next(item for item in core.cards(state, now=NOW, cfg={}) if item["id"] == "agy")
        gemini = next(g for g in card["groups"] if g["pool_id"] == "agy-gemini")
        p3 = next(g for g in card["groups"] if g["pool_id"] == "agy-3p")
        self.assertEqual(gemini["health"], "hot")
        self.assertEqual(p3["health"], "ok")
        self.assertEqual(card["health"], "hot")
        self.assertFalse(card["picked"])

    def test_missing_antigravity_card_is_error_muted_not_pick(self):
        cards = core.cards({"written_at": NOW.isoformat(), "scores": {}, "subscriptions": {}}, cfg={})
        card = next(item for item in cards if item["id"] == "agy")
        self.assertEqual(card["health"], "error")
        self.assertFalse(card["picked"])
        self.assertIsNone(card["summary"])

    def test_render_text_shows_no_routing_pick_language(self):
        scores = {"codex": pace.assess(reading("codex", 64, 84), NOW, CFG)}
        text = core.render_text({"scores": scores, "subscriptions": {}, "written_at": NOW.isoformat()}, cfg={})
        self.assertIn("P: -14%", text)
        self.assertIn("[hot]", text)
        self.assertNotIn("Routing would pick", text)
        self.assertNotIn("Routing would use on-demand", text)
        self.assertNotIn("<- current pick", text)
        self.assertNotIn("<- current model", text)

    def test_explicit_empty_cfg_is_isolated_from_host_plugin_config(self):
        from unittest.mock import patch
        host_overrides = {"disabled_subscriptions": ["claude", "agy-3p"], "reserve": {"agy-gemini": 0.30}}
        subs = {
            "claude": lambda: reading("claude", 20.0, 84),
            "agy": lambda: agy_reading(NOW, gemini_rem=0.45, gemini_reset_h=84, gemini_5h=0.90,
                                       p3_rem=0.80, p3_reset_h=84, p3_5h=0.90),
        }
        with patch.object(core, "_load_plugin_config", return_value=host_overrides), \
                tempfile.TemporaryDirectory() as tmp:
            isolated = core.collect(now=NOW, read=subs, read_openrouter=ok_openrouter,
                                    read_cheaper=ok_cheaper, path=Path(tmp) / "iso.json", cfg={})
            self.assertIn("claude", isolated["scores"])
            self.assertIn("agy-3p", isolated["scores"])
            self.assertAlmostEqual(isolated["scores"]["agy-gemini"]["p_points"], -5.0)

            hosted = core.collect(now=NOW, read=subs, read_openrouter=ok_openrouter,
                                  read_cheaper=ok_cheaper, path=Path(tmp) / "host.json")
            host_text = core.render_text(hosted, now=NOW)
            self.assertNotIn("claude", hosted["scores"])
            self.assertNotIn("agy-3p", hosted["scores"])
            self.assertAlmostEqual(hosted["scores"]["agy-gemini"]["p_points"], -20.0)
            self.assertIn("[hot]", host_text)
            self.assertIn("not eligible: disabled", host_text)


class ReaderParseTests(unittest.TestCase):
    def test_supergrok_billing(self):
        body = {"config": {"currentPeriod": {"type": "USAGE_PERIOD_TYPE_WEEKLY", "start": "2026-11-02T23:51:44Z",
                                             "end": "2026-11-09T23:51:44Z"},
                           "creditUsagePercent": 19.0, "productUsage": [{"product": "GrokBuild", "usagePercent": 13.0}]}}
        p = readers.parse_supergrok_billing(body)
        self.assertEqual(p["windows"][0]["used_percent"], 19.0)
        self.assertEqual(p["products"][0]["product"], "GrokBuild")

    def test_openrouter_details(self):
        d = readers.parse_openrouter_details(["Credits balance: $92.83",
                                              "API key usage: $1.50 total • $0.25 today • $1.00 this week • $1.50 this month"])
        self.assertEqual(d, {"balance": 92.83, "today": 0.25, "week": 1.0, "month": 1.5})


if __name__ == "__main__":
    unittest.main()
