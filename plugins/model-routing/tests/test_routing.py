"""Unit tests for pace, latch, on-demand and the collector. Pure: fake readers, temp state dir.
Run: python3 -I -m unittest discover -s tests (from the repo root)."""
import json
import sys
import tempfile
import unittest
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import core
import pace
import readers

NOW = datetime(2026, 11, 8, 18, 0, tzinfo=UTC)
CFG = dict(pace.DEFAULTS)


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

    def test_reset_passed_is_pending(self):
        s = pace.assess(reading("codex", 10, -1), NOW, CFG)
        self.assertFalse(s["eligible"])
        self.assertEqual(s["reason"], "new week not published yet")


class LatchTests(unittest.TestCase):
    def scores(self, a, b):
        return {"claude": {"eligible": True, "reserve_only": False, "slack": a},
                "codex": {"eligible": True, "reserve_only": False, "slack": b}}

    def test_needs_two_fresh_samples(self):
        latch = pace.update_latch({}, self.scores(0.3, 0.1), {"claude": "t1", "codex": "t1"}, CFG)
        self.assertEqual(latch["incumbent"], "claude")
        latch = pace.update_latch(latch, self.scores(0.1, 0.3), {"claude": "t2", "codex": "t2"}, CFG)
        self.assertEqual(latch["incumbent"], "claude")
        # Same observation again is not a new sample.
        latch = pace.update_latch(latch, self.scores(0.1, 0.3), {"claude": "t2", "codex": "t2"}, CFG)
        self.assertEqual(latch["incumbent"], "claude")
        latch = pace.update_latch(latch, self.scores(0.1, 0.3), {"claude": "t3", "codex": "t3"}, CFG)
        self.assertEqual(latch["incumbent"], "codex")

    def test_small_lead_holds(self):
        latch = {"incumbent": "claude"}
        for t in ("a", "b", "c"):
            latch = pace.update_latch(latch, self.scores(0.20, 0.25), {"claude": t, "codex": t}, CFG)
        self.assertEqual(latch["incumbent"], "claude")

    def test_ineligible_incumbent_drops_at_once(self):
        sc = self.scores(0.3, 0.1)
        sc["claude"]["eligible"] = False
        latch = pace.update_latch({"incumbent": "claude"}, sc, {"codex": "t"}, CFG)
        self.assertEqual(latch["incumbent"], "codex")

    def test_negative_pace_incumbent_drops_immediately_for_positive_sub(self):
        # Even when lead (0.06) is smaller than latch_lead (0.10), a negative-pace incumbent
        # must immediately yield to a positive-pace subscription.
        latch = pace.update_latch(
            {"incumbent": "codex", "seen": {"codex": "t1", "agy-gemini": "t1"}},
            {
                "codex": {"eligible": True, "reserve_only": False, "slack": -0.03},
                "agy-gemini": {"eligible": True, "reserve_only": False, "slack": 0.03},
            },
            {"codex": "t2", "agy-gemini": "t2"},
            CFG,
        )
        self.assertEqual(latch["incumbent"], "agy-gemini")
        self.assertEqual(latch["event"], "codex over pace")


class OnDemandTests(unittest.TestCase):
    def s(self, slack, fresh=True, eligible=True, reserve_only=False):
        return {"fresh": fresh, "eligible": eligible, "reserve_only": reserve_only, "slack": slack}

    def test_enter_immediately_when_all_eligible_are_negative_pace(self):
        self.assertTrue(pace.update_on_demand(False, {"a": self.s(-0.01), "b": self.s(-0.10)}, CFG)[0])
        self.assertFalse(pace.update_on_demand(False, {"a": self.s(-0.12), "b": self.s(0.0)}, CFG)[0])
        self.assertFalse(pace.update_on_demand(False, {"a": self.s(-0.12), "b": self.s(0.05)}, CFG)[0])

    def test_failed_disabled_or_benched_subs_do_not_block_on_demand(self):
        sc = {
            "claude": {"fresh": False, "eligible": False, "reserve_only": False, "slack": None},
            "codex": self.s(-0.03),
            "supergrok": self.s(-0.13),
            "agy-3p": self.s(0.20, eligible=False),  # 5h benched
        }
        active, reason = pace.update_on_demand(False, sc, CFG)
        self.assertTrue(active)
        self.assertIn("over pace", reason)

    def test_zero_eligible_subs_or_reserve_only_starts_on_demand(self):
        sc_none = {"claude": {"fresh": False, "eligible": False, "slack": None}}
        self.assertTrue(pace.update_on_demand(False, sc_none, CFG)[0])
        sc_reserve = {"claude": self.s(0.0, reserve_only=True), "codex": self.s(-0.05)}
        self.assertTrue(pace.update_on_demand(False, sc_reserve, CFG)[0])

    def test_stay_until_any_eligible_sub_recovers(self):
        self.assertTrue(pace.update_on_demand(True, {"a": self.s(-0.05), "b": self.s(-0.01)}, CFG)[0])
        self.assertTrue(pace.update_on_demand(True, {"a": self.s(0.10, eligible=False), "b": self.s(-0.02)}, CFG)[0])
        self.assertTrue(pace.update_on_demand(True, {"a": self.s(0.0, reserve_only=True), "b": self.s(-0.02)}, CFG)[0])
        self.assertFalse(pace.update_on_demand(True, {"a": self.s(0.0), "b": self.s(-0.2)}, CFG)[0])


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


class CardTests(unittest.TestCase):
    def test_sign_and_order_match_alex_format(self):
        # Over pace shows minus (red) and sorts first; headroom shows plus.
        scores = {"claude": pace.assess(reading("claude", 98, 84), NOW, CFG),
                  "codex": pace.assess(reading("codex", 10, 84), NOW, CFG)}
        cs = core.cards({"scores": scores, "subscriptions": {}}, cfg={})
        self.assertEqual(cs[0]["id"], "claude")
        self.assertLess(cs[0]["pace_delta"], 0)
        self.assertGreater(cs[1]["pace_delta"], 0)
        text = core.render_text({"scores": scores, "subscriptions": {}, "written_at": NOW.isoformat()}, cfg={})
        self.assertIn("98%  P: -", text)
        self.assertIn("over pace", text)


class CollectTests(unittest.TestCase):
    def test_collect_writes_state_and_keeps_last_good(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "state.json"
            ok = {"claude": lambda: reading("claude", 16, 127), "codex": lambda: reading("codex", 10, 100),
                  "supergrok": lambda: reading("supergrok", 19, 30)}
            orr = lambda: {"id": "openrouter", "status": "ok", "observed_at": NOW.isoformat(), "spend": {"today": 0.0}}
            st = core.collect(now=NOW, read=ok, read_openrouter=orr, read_cheaper=offline_cheaper, path=path, cfg={})
            self.assertIsNotNone(st["pick"])
            self.assertFalse(st["warning"]["active"])
            self.assertEqual(oct(path.stat().st_mode & 0o777), "0o600")
            failing = dict(ok, supergrok=lambda: {"id": "supergrok", "status": "failed", "error": "HTTP 401"})
            st2 = core.collect(now=NOW + timedelta(minutes=15), read=failing, read_openrouter=orr, read_cheaper=offline_cheaper, path=path, cfg={})
            self.assertEqual(st2["subscriptions"]["supergrok"]["status"], "failed")
            self.assertIn("observed_at", st2["subscriptions"]["supergrok"])  # last good kept
            self.assertTrue(st2["warning"]["active"])
            self.assertEqual(st2["last_transition"], "usage data unavailable")
            text = core.render_text(st2, cfg={})
            self.assertIn("P: ", text)
            self.assertIn("Warning", text)
            rows = (Path(tmp) / "history.jsonl").read_text().splitlines()
            self.assertEqual(len(rows), 2)
            json.loads(rows[0])


def ok_cheaper(active_model="deepseek-v4.1-flash-1017"):
    return {
        "id": "cheaperinference",
        "status": "ok",
        "observed_at": NOW.isoformat(),
        "spend": {"today": 0.77, "week": 21.15, "month": 41.02, "balance": 57.03},
        "active_model": active_model,
        "models": [
            {"id": "deepseek-v4.1-flash-1017", "provider": "DeepSeek", "input": 0.026, "output": 0.099, "discount": 53.6, "free": False},
            {"id": "deepseek-v4.1-flash-1017-fast", "provider": "DeepSeek", "input": 0.51, "output": 2.04, "discount": 15.0, "free": False},
        ],
    }


def ok_openrouter():
    return {"id": "openrouter", "status": "ok", "observed_at": NOW.isoformat(),
            "spend": {"today": 0.02, "week": 0.27, "month": 35.99, "balance": 91.56}}


def failed_openrouter():
    return {"id": "openrouter", "status": "failed", "error": "offline"}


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


class PaceScorerScenarioTests(unittest.TestCase):
    """End-to-end scenarios matching Alex's routing policy and real live snapshot."""

    def test_case_a_real_live_snapshot_picks_agy_gemini(self):
        # Live snapshot shape: claude failed, codex -3.9 pp, supergrok -13.3 pp,
        # agy-gemini +36.9 pp (82.5% 5h left), agy-3p 5h benched (0% left).
        live_now = datetime(2026, 12, 12, 18, 15, 51, tzinfo=UTC)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "state.json"
            # Seed stale incumbent "codex" as live state.json had before the fix.
            path.write_text(json.dumps({
                "latch": {"incumbent": "codex", "challenger": None, "streak": 0, "seen": {}},
                "on_demand": {"active": False, "reason": ""},
            }))
            subs = {
                "claude": lambda: {"id": "claude", "status": "failed", "error": "no usage returned"},
                "codex": lambda: {"id": "codex", "status": "ok", "observed_at": live_now.isoformat(),
                                  "windows": [{"kind": "week", "label": "Weekly", "used_percent": 12.0,
                                               "reset_at": "2026-12-19T04:40:40+00:00"}]},
                "supergrok": lambda: {"id": "supergrok", "status": "ok", "observed_at": live_now.isoformat(),
                                      "windows": [{"kind": "week", "label": "Week", "used_percent": 78.0,
                                                   "reset_at": "2026-12-14T23:51:44.676+00:00"}]},
                "agy": lambda: agy_reading(live_now, gemini_rem=0.390711, gemini_reset_h=3.595, gemini_5h=0.8247,
                                           p3_rem=0.50, p3_reset_h=165.91, p3_5h=0.0, p3_5h_reset_h=2.91),
            }
            st = core.collect(now=live_now, read=subs, read_openrouter=ok_openrouter,
                              read_cheaper=ok_cheaper, path=path, cfg={})
        self.assertFalse(st["on_demand"]["active"])
        self.assertEqual(st["pick"], {
            "subscription": "agy-gemini",
            "provider": "hermes-agy",
            "model": "gemini-4-neon",
        })
        self.assertGreater(st["scores"]["agy-gemini"]["p_points"], 35.0)
        self.assertTrue(st["scores"]["agy-gemini"]["eligible"])
        self.assertFalse(st["scores"]["agy-3p"]["eligible"])
        self.assertIn("nearly empty", st["scores"]["agy-3p"]["reason"])
        self.assertLess(st["scores"]["codex"]["p_points"], 0.0)
        self.assertLess(st["scores"]["supergrok"]["p_points"], 0.0)
        text = core.render_text(st, now=live_now, cfg={})
        self.assertIn("Antigravity Gemini (hermes-agy / gemini-4-neon)", text)

    def test_case_b_all_active_big_subs_negative_switches_to_cheaperinference_deepseek(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "state.json"
            subs = {
                "claude": lambda: {"id": "claude", "status": "failed", "error": "no usage returned"},
                "codex": lambda: reading("codex", 54.0, 84),       # -4 pp
                "supergrok": lambda: reading("supergrok", 61.0, 84),  # -13.5 pp
                "agy": lambda: agy_reading(NOW, gemini_rem=0.48, gemini_reset_h=84, gemini_5h=0.80,
                                           p3_rem=0.45, p3_reset_h=84, p3_5h=0.80),  # -2 pp, -5 pp
            }
            st = core.collect(now=NOW, read=subs, read_openrouter=ok_openrouter,
                              read_cheaper=ok_cheaper, path=path, cfg={})
        self.assertTrue(st["on_demand"]["active"])
        self.assertEqual(st["pick"], {
            "subscription": "cheaperinference",
            "provider": "custom:cheaperinference",
            "model": "deepseek-v4.1-flash-1017",
        })
        text = core.render_text(st, now=NOW, cfg={})
        self.assertIn("Cheaper Inference (custom:cheaperinference / deepseek-v4.1-flash-1017)", text)

    def test_case_b2_falls_back_to_openrouter_only_when_cheaperinference_unavailable(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "state.json"
            subs = {
                "claude": lambda: {"id": "claude", "status": "failed", "error": "disabled"},
                "codex": lambda: reading("codex", 55.0, 84),
                "supergrok": lambda: reading("supergrok", 60.0, 84),
                "agy": lambda: agy_reading(NOW, gemini_rem=0.45, gemini_reset_h=84, gemini_5h=0.80,
                                           p3_rem=0.45, p3_reset_h=84, p3_5h=0.80),
            }
            st = core.collect(now=NOW, read=subs, read_openrouter=ok_openrouter,
                              read_cheaper=offline_cheaper, path=path, cfg={})
        self.assertTrue(st["on_demand"]["active"])
        self.assertEqual(st["pick"], {
            "subscription": "openrouter",
            "provider": "openrouter",
            "model": "deepseek/deepseek-v4.1-flash-1017",
        })

    def test_case_b3_cheaperinference_picks_deepseek_even_when_active_model_is_none(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "state.json"
            subs = {"codex": lambda: reading("codex", 55.0, 84)}
            st = core.collect(now=NOW, read=subs, read_openrouter=ok_openrouter,
                              read_cheaper=lambda: ok_cheaper(active_model=None), path=path, cfg={})
        self.assertTrue(st["on_demand"]["active"])
        self.assertEqual(st["pick"]["provider"], "custom:cheaperinference")
        self.assertEqual(st["pick"]["model"], "deepseek-v4.1-flash-1017")

    def test_case_c_recovery_of_any_big_sub_exits_cheaperinference(self):
        for recovered, expected_model, expected_provider in (
            ("agy-gemini", "gemini-4-neon", "hermes-agy"),
            ("agy-3p", "claude-opus-5-5", "hermes-agy"),
            ("codex", "gpt-6.1-sol", "openai-codex"),
            ("supergrok", "grok-4.7", "xai-oauth"),
        ):
            with self.subTest(recovered=recovered), tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / "state.json"
                all_neg = {
                    "claude": lambda: {"id": "claude", "status": "failed", "error": "disabled"},
                    "codex": lambda: reading("codex", 55.0, 84),
                    "supergrok": lambda: reading("supergrok", 60.0, 84),
                    "agy": lambda: agy_reading(NOW, gemini_rem=0.45, gemini_reset_h=84, gemini_5h=0.80,
                                               p3_rem=0.45, p3_reset_h=84, p3_5h=0.80),
                }
                st1 = core.collect(now=NOW, read=all_neg, read_openrouter=ok_openrouter,
                                   read_cheaper=ok_cheaper, path=path, cfg={})
                self.assertTrue(st1["on_demand"]["active"])
                self.assertEqual(st1["pick"]["subscription"], "cheaperinference")

                t2 = NOW + timedelta(minutes=15)
                next_subs = {
                    "claude": lambda: {"id": "claude", "status": "failed", "error": "disabled"},
                    "codex": lambda: {**reading("codex", 45.0 if recovered == "codex" else 55.0, 84),
                                      "observed_at": t2.isoformat()},
                    "supergrok": lambda: {**reading("supergrok", 40.0 if recovered == "supergrok" else 60.0, 84),
                                          "observed_at": t2.isoformat()},
                    "agy": lambda: agy_reading(
                        t2,
                        gemini_rem=0.55 if recovered == "agy-gemini" else 0.45, gemini_reset_h=84, gemini_5h=0.80,
                        p3_rem=0.55 if recovered == "agy-3p" else 0.45, p3_reset_h=84, p3_5h=0.80,
                    ),
                }
                st2 = core.collect(now=t2, read=next_subs, read_openrouter=ok_openrouter,
                                   read_cheaper=ok_cheaper, path=path, cfg={})
                self.assertFalse(st2["on_demand"]["active"])
                self.assertEqual(st2["pick"], {
                    "subscription": recovered,
                    "provider": expected_provider,
                    "model": expected_model,
                })

    def test_case_d_agy_5h_benching_is_independent_per_pool(self):
        # Gemini 5h nearly empty (<3%) while weekly is positive -> benched;
        # Claude/GPT pool positive weekly + healthy 5h -> picks agy-3p!
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "state.json"
            subs = {
                "codex": lambda: reading("codex", 55.0, 84),
                "supergrok": lambda: reading("supergrok", 60.0, 84),
                "agy": lambda: agy_reading(NOW, gemini_rem=0.80, gemini_reset_h=84, gemini_5h=0.02,
                                           p3_rem=0.70, p3_reset_h=84, p3_5h=0.50),
            }
            st = core.collect(now=NOW, read=subs, read_openrouter=ok_openrouter,
                              read_cheaper=ok_cheaper, path=path, cfg={})
        self.assertFalse(st["on_demand"]["active"])
        self.assertFalse(st["scores"]["agy-gemini"]["eligible"])
        self.assertTrue(st["scores"]["agy-3p"]["eligible"])
        self.assertEqual(st["pick"], {
            "subscription": "agy-3p",
            "provider": "hermes-agy",
            "model": "claude-opus-5-5",
        })

        # Now bench BOTH agy pools on 5h -> immediately switches to CheaperInference DeepSeek!
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "state.json"
            subs_both_benched = {
                "codex": lambda: reading("codex", 55.0, 84),
                "supergrok": lambda: reading("supergrok", 60.0, 84),
                "agy": lambda: agy_reading(NOW, gemini_rem=0.80, gemini_reset_h=84, gemini_5h=0.01,
                                           p3_rem=0.70, p3_reset_h=84, p3_5h=0.02),
            }
            st2 = core.collect(now=NOW, read=subs_both_benched, read_openrouter=ok_openrouter,
                               read_cheaper=ok_cheaper, path=path, cfg={})
        self.assertTrue(st2["on_demand"]["active"])
        self.assertEqual(st2["pick"]["subscription"], "cheaperinference")

    def test_case_e_two_positive_agy_pools_respect_latch_hysteresis(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "state.json"
            t1 = NOW
            st1 = core.collect(
                now=t1,
                read={"agy": lambda: agy_reading(t1, gemini_rem=0.80, gemini_reset_h=84, gemini_5h=0.90,
                                                 p3_rem=0.60, p3_reset_h=84, p3_5h=0.90)},
                read_openrouter=ok_openrouter, read_cheaper=ok_cheaper, path=path, cfg={},
            )
            self.assertEqual(st1["pick"]["subscription"], "agy-gemini")

            # agy-3p leads by +20 pp (> 10 pp latch_lead): needs 2 fresh samples to flip.
            t2 = t1 + timedelta(minutes=15)
            st2 = core.collect(
                now=t2,
                read={"agy": lambda: agy_reading(t2, gemini_rem=0.60, gemini_reset_h=84, gemini_5h=0.90,
                                                 p3_rem=0.80, p3_reset_h=84, p3_5h=0.90)},
                read_openrouter=ok_openrouter, read_cheaper=ok_cheaper, path=path, cfg={},
            )
            self.assertEqual(st2["pick"]["subscription"], "agy-gemini")
            self.assertEqual(st2["latch"]["streak"], 1)

            t3 = t2 + timedelta(minutes=15)
            st3 = core.collect(
                now=t3,
                read={"agy": lambda: agy_reading(t3, gemini_rem=0.60, gemini_reset_h=84, gemini_5h=0.90,
                                                 p3_rem=0.80, p3_reset_h=84, p3_5h=0.90)},
                read_openrouter=ok_openrouter, read_cheaper=ok_cheaper, path=path, cfg={},
            )
            self.assertEqual(st3["pick"]["subscription"], "agy-3p")
            self.assertEqual(st3["pick"]["model"], "claude-opus-5-5")

    def test_unused_agy_bucket_is_non_negative_and_eligible(self):
        # 100% remaining (used == 0%) even with reset slid 8 days out or missing -> slack >= 0, eligible!
        for reset_h, missing_reset in ((168, False), (192, False), (0, True)):
            with self.subTest(reset_h=reset_h, missing_reset=missing_reset), tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / "state.json"
                subs = {
                    "codex": lambda: reading("codex", 55.0, 84),
                    "agy": lambda: agy_reading(
                        NOW, gemini_rem=1.0, gemini_reset_h=reset_h, gemini_5h=1.0,
                        gemini_reset_at_override=missing_reset,
                        p3_rem=0.40, p3_reset_h=84, p3_5h=0.50,
                    ),
                }
                st = core.collect(now=NOW, read=subs, read_openrouter=ok_openrouter,
                                  read_cheaper=ok_cheaper, path=path, cfg={})
                self.assertFalse(st["on_demand"]["active"])
                self.assertTrue(st["scores"]["agy-gemini"]["eligible"])
                self.assertGreaterEqual(st["scores"]["agy-gemini"]["slack"], 0.0)
                self.assertEqual(st["pick"]["subscription"], "agy-gemini")

    def test_reserve_only_loses_to_cheaperinference_but_rescues_if_payg_down(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "state.json"
            subs = {
                "supergrok": lambda: reading("supergrok", 96.0, 2),  # 4% left <= 5% reserve -> reserve_only
                "codex": lambda: reading("codex", 55.0, 84),         # negative pace
            }
            st = core.collect(now=NOW, read=subs, read_openrouter=ok_openrouter,
                              read_cheaper=ok_cheaper, path=path, cfg={})
            self.assertTrue(st["scores"]["supergrok"]["reserve_only"])
            self.assertTrue(st["on_demand"]["active"])
            self.assertEqual(st["pick"]["subscription"], "cheaperinference")

            # If BOTH pay-per-use providers fail, fall back cleanly to the reserve/available sub.
            st_down = core.collect(now=NOW, read=subs, read_openrouter=failed_openrouter,
                                   read_cheaper=offline_cheaper, path=Path(tmp) / "down.json", cfg={})
            self.assertFalse(st_down["on_demand"]["active"])
            self.assertIsNotNone(st_down["pick"])

    def test_config_overrides_disabled_and_reserve_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "state.json"
            subs = {
                "claude": lambda: {"id": "claude", "status": "failed", "error": "disabled"},
                "codex": lambda: reading("codex", 20.0, 84),  # +30 pp, forced reserve_only
                "agy": lambda: agy_reading(NOW, gemini_rem=0.45, gemini_reset_h=84, gemini_5h=0.80,
                                           p3_rem=0.70, p3_reset_h=84, p3_5h=0.80),  # +20 pp, disabled
            }
            st = core.collect(
                now=NOW, read=subs, read_openrouter=ok_openrouter, read_cheaper=ok_cheaper,
                path=path, cfg={"disabled_subscriptions": ["claude", "agy-3p"], "reserve_only": ["codex"]},
            )
            self.assertNotIn("claude", st["scores"])
            self.assertNotIn("agy-3p", st["scores"])
            self.assertIn("agy-gemini", st["scores"])
            self.assertFalse(st["warning"]["active"])
            self.assertTrue(st["scores"]["codex"]["reserve_only"])
            self.assertTrue(st["on_demand"]["active"])
            self.assertEqual(st["pick"]["subscription"], "cheaperinference")

    def test_cfg_overrides_flow_through_collect_cards_and_render_text(self):
        # Regression: cards(), render_text(), and agy_view() must honor reserve, reserve_only,
        # and disabled_subscriptions identically to collect().
        override = {
            "reserve": {"agy-gemini": 0.20},
            "reserve_only": ["agy-3p", "codex"],
            "disabled_subscriptions": ["claude"],
        }
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "state.json"
            subs = {
                "claude": lambda: reading("claude", 10.0, 84),
                "codex": lambda: reading("codex", 20.0, 84),  # +30 pp, forced reserve_only
                # Halfway through week (elapsed=0.5): 55% remaining vs 0.60 reserve line -> -5.0 pp!
                "agy": lambda: agy_reading(NOW, gemini_rem=0.55, gemini_reset_h=84, gemini_5h=0.90,
                                           p3_rem=0.80, p3_reset_h=84, p3_5h=0.90),
            }
            st = core.collect(now=NOW, read=subs, read_openrouter=ok_openrouter,
                              read_cheaper=ok_cheaper, path=path, cfg=override)
            cs = core.cards(st, now=NOW, cfg=override)
            text = core.render_text(st, now=NOW, cfg=override)

        self.assertTrue(st["on_demand"]["active"])
        self.assertEqual(st["pick"]["subscription"], "cheaperinference")
        self.assertAlmostEqual(st["scores"]["agy-gemini"]["p_points"], -5.0)
        self.assertTrue(st["scores"]["agy-3p"]["reserve_only"])

        codex_card = next(c for c in cs if c["id"] == "codex")
        self.assertTrue(codex_card["reserve_only"])

        agy_card = next(c for c in cs if c["id"] == "agy")
        self.assertAlmostEqual(agy_card["pace_delta"], -5.0)
        self.assertAlmostEqual(agy_card["summary"]["pace_delta"], -5.0)
        gemini_group = next(g for g in agy_card["groups"] if g["pool_id"] == "agy-gemini")
        p3_group = next(g for g in agy_card["groups"] if g["pool_id"] == "agy-3p")
        self.assertAlmostEqual(gemini_group["pace_delta"], -5.0)
        self.assertTrue(p3_group["reserve_only"])
        self.assertIn("in reserve", text)
        self.assertIn("P: -5%", text)

    def test_disabled_agy_pool_and_unused_bucket_summary_pace(self):
        # Unused bucket (remaining_fraction=1.0, reset_at=None) aligns summary pace_delta to 0.0;
        # disabled agy-3p is skipped from scoring and marked disabled on its group card.
        sub = agy_reading(NOW, gemini_rem=1.0, gemini_reset_h=0, gemini_5h=1.0,
                          gemini_reset_at_override=True, p3_rem=0.80, p3_reset_h=84, p3_5h=0.90)
        card = core.agy_view(sub, NOW, {"disabled_subscriptions": ["agy-3p"]})
        self.assertEqual(card["pace_delta"], 0.0)
        self.assertEqual(card["summary"]["pace_delta"], 0.0)
        self.assertEqual(card["summary"]["pace_used_percent"], 0.0)
        p3_group = next(g for g in card["groups"] if g["pool_id"] == "agy-3p")
        self.assertTrue(p3_group["disabled"])
        self.assertFalse(p3_group["eligible"])
        self.assertEqual(p3_group["reason"], "disabled")

    def test_disabled_agy_combinations_drive_summary_primary_metrics_and_cli_render(self):
        # Gemini negative (-10 pp), 3p positive (+30 pp, 60% 5h left).
        sub = agy_reading(NOW, gemini_rem=0.40, gemini_reset_h=84, gemini_5h=0.90,
                          p3_rem=0.80, p3_reset_h=84, p3_5h=0.60)
        # 1) Only agy-gemini disabled -> summary & top-level card fall through to active agy-3p.
        with tempfile.TemporaryDirectory() as tmp:
            st = core.collect(
                now=NOW,
                read={"agy": lambda: sub},
                read_openrouter=ok_openrouter,
                read_cheaper=ok_cheaper,
                path=Path(tmp) / "one.json",
                cfg={"disabled_subscriptions": ["agy-gemini"]},
            )
            cs = core.cards(st, now=NOW, cfg={"disabled_subscriptions": ["agy-gemini"]})
            text = core.render_text(st, now=NOW, cfg={"disabled_subscriptions": ["agy-gemini"]})
        self.assertEqual(st["pick"]["subscription"], "agy-3p")
        agy_card = next(c for c in cs if c["id"] == "agy")
        self.assertTrue(agy_card["eligible"])
        self.assertEqual(agy_card["summary"]["group_name"], "Claude and GPT models")
        self.assertAlmostEqual(agy_card["summary"]["pace_delta"], 30.0)
        self.assertAlmostEqual(agy_card["pace_delta"], 30.0)
        self.assertAlmostEqual(agy_card["used_percent"], 20.0)
        self.assertAlmostEqual(agy_card["short_used_percent"], 40.0)
        gemini_group = next(g for g in agy_card["groups"] if g["pool_id"] == "agy-gemini")
        self.assertTrue(gemini_group["disabled"])
        self.assertIsNone(gemini_group["pace_delta"])
        self.assertIn("Primary weekly: Claude and GPT models", text)

        # 2) Both pools disabled (["agy"] or ["agy-gemini", "agy-3p"]) -> no summary, no top-level pace.
        for disabled_list in (["agy"], ["agy-gemini", "agy-3p"]):
            with self.subTest(disabled=disabled_list):
                card = core.agy_view(sub, NOW, {"disabled_subscriptions": disabled_list})
                self.assertIsNone(card["summary"])
                self.assertIsNone(card["pace_delta"])
                self.assertIsNone(card["used_percent"])
                self.assertFalse(card["eligible"])
                self.assertEqual(card["reason"], "disabled")
                self.assertTrue(all(g["disabled"] and g["pace_delta"] is None for g in card["groups"]))
                rendered = core.render_text(
                    {"written_at": NOW.isoformat(), "scores": {}, "subscriptions": {"agy": sub}},
                    now=NOW,
                    cfg={"disabled_subscriptions": disabled_list},
                )
                self.assertIn("All Antigravity pools are disabled.", rendered)
                self.assertNotIn("No weekly group reading.", rendered)

    def test_total_outage_on_demand_without_pick_renders_neutral_message(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "state.json"
            subs = {"claude": lambda: {"id": "claude", "status": "failed", "error": "down"}}
            st = core.collect(now=NOW, read=subs, read_openrouter=failed_openrouter,
                              read_cheaper=offline_cheaper, path=path, cfg={})
            self.assertTrue(st["on_demand"]["active"])
            self.assertIsNone(st["pick"])
            text = core.render_text(st, now=NOW, cfg={})
        self.assertIn("Routing has no pick (on-demand unavailable:", text)
        self.assertNotIn("Routing would use on-demand Cheaper Inference", text)

    def test_explicit_empty_cfg_is_isolated_from_host_plugin_config(self):
        host_overrides = {
            "disabled_subscriptions": ["claude", "agy-3p"],
            "reserve": {"agy-gemini": 0.30},
        }
        subs = {
            "claude": lambda: reading("claude", 20.0, 84),
            "agy": lambda: agy_reading(NOW, gemini_rem=0.55, gemini_reset_h=84, gemini_5h=0.90,
                                       p3_rem=0.80, p3_reset_h=84, p3_5h=0.90),
        }
        with patch.object(core, "_load_plugin_config", return_value=host_overrides), tempfile.TemporaryDirectory() as tmp:
            # Explicit cfg={} stays completely isolated from host overrides.
            isolated = core.collect(now=NOW, read=subs, read_openrouter=ok_openrouter,
                                    read_cheaper=ok_cheaper, path=Path(tmp) / "iso.json", cfg={})
            iso_cards = core.cards(isolated, now=NOW, cfg={})
            self.assertIn("claude", isolated["scores"])
            self.assertIn("agy-3p", isolated["scores"])
            self.assertAlmostEqual(isolated["scores"]["agy-gemini"]["p_points"], 5.0)
            iso_agy = next(c for c in iso_cards if c["id"] == "agy")
            self.assertAlmostEqual(iso_agy["summary"]["pace_delta"], 5.0)

            # Default cfg=None honors host overrides consistently across collect/cards/render_text.
            hosted = core.collect(now=NOW, read=subs, read_openrouter=ok_openrouter,
                                  read_cheaper=ok_cheaper, path=Path(tmp) / "host.json")
            host_cards = core.cards(hosted, now=NOW)
            host_text = core.render_text(hosted, now=NOW)
            self.assertNotIn("claude", hosted["scores"])
            self.assertNotIn("agy-3p", hosted["scores"])
            self.assertAlmostEqual(hosted["scores"]["agy-gemini"]["p_points"], -10.0)
            host_agy = next(c for c in host_cards if c["id"] == "agy")
            self.assertAlmostEqual(host_agy["summary"]["pace_delta"], -10.0)
            self.assertIn("not eligible: disabled", host_text)


if __name__ == "__main__":
    unittest.main()
