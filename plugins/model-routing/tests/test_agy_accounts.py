"""DER-1041 multi-login Antigravity account meter tests. Offline fakes only, zero inference."""

import hashlib
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from datetime import UTC, datetime, timedelta
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import core
import pace
import readers
from test_agy import (
    SECRET_PROSE,
    SECRET_STDERR,
    USAGE_ARGV,
    completed,
    envelope,
    found,
    missing,
    offline_cheaper,
    routed_readers,
)

NOW = datetime(2027, 1, 1, 12, 0, tzinfo=UTC)


def text_proc(stdout="", code=0, stderr=""):
    out = stdout.encode() if isinstance(stdout, str) else stdout
    err = stderr.encode() if isinstance(stderr, str) else stderr
    return subprocess.CompletedProcess(["agy"], code, stdout=out, stderr=err)


class FakeClock:
    def __init__(self, moment=NOW):
        self.moment = moment

    def __call__(self):
        return self.moment

    def advance(self, seconds):
        self.moment = self.moment + timedelta(seconds=seconds)


def account_groups(
    now=NOW,
    *,
    gem_rem=0.42,
    gem_5h=0.90,
    p3_rem=0.15,
    p3_5h=0.70,
    gem_reset_h=84.0,
    p3_reset_h=84.0,
    gem_5h_h=2.0,
    p3_5h_h=2.0,
    include_gemini=True,
    include_3p=True,
):
    result = []
    if include_gemini:
        result.append(
            {
                "name": "Gemini Models",
                "description": SECRET_PROSE,
                "buckets": [
                    {
                        "id": "gemini-weekly",
                        "name": "Week",
                        "description": SECRET_PROSE,
                        "window": "weekly",
                        "remaining_fraction": gem_rem,
                        "reset_time": (now + timedelta(hours=gem_reset_h)).isoformat(),
                    },
                    {
                        "id": "gemini-5h",
                        "name": "Five hours",
                        "window": "5h",
                        "remaining_fraction": gem_5h,
                        "reset_time": (now + timedelta(hours=gem_5h_h)).isoformat(),
                    },
                ],
            }
        )
    if include_3p:
        result.append(
            {
                "name": "Claude and GPT models",
                "buckets": [
                    {
                        "id": "3p-weekly",
                        "name": "Week",
                        "window": "weekly",
                        "remaining_fraction": p3_rem,
                        "reset_time": (now + timedelta(hours=p3_reset_h)).isoformat(),
                    },
                    {
                        "id": "3p-5h",
                        "name": "Five hours",
                        "window": "5h",
                        "remaining_fraction": p3_5h,
                        "reset_time": (now + timedelta(hours=p3_5h_h)).isoformat(),
                    },
                ],
            }
        )
    return result


MODELS_TEXT = "gemini-4-neon-high\tGemini 4 Neon\ngemini-4-neon-low\tGemini 4 Neon\nclaude-opus-5-5-high\tClaude Opus 5.5\n"


def accounts_config(accounts):
    return {"plugins": {"entries": {"hermes-agy": {"accounts": accounts}}}}


class FakeAgy:
    """Routes each fake CLI argv to a scripted response and records every spawn."""

    def __init__(self, responses, clock=None):
        self.responses = responses
        self.calls = []
        self.clock = clock
        self._lock = threading.Lock()

    def __call__(self, argv, **kwargs):
        args = list(argv)
        with self._lock:
            if self.clock is not None:
                self.clock.advance(1)
            self.calls.append((args, kwargs))
            key = " ".join(args[1:])
            value = self.responses.get(key)
        if value is None:
            raise AssertionError(f"unexpected agy argv: {args}")
        if callable(value):
            value = value(args, kwargs)
        if isinstance(value, BaseException):
            raise value
        return value

    def keys(self):
        return [" ".join(args[1:]) for args, _ in self.calls]


class IsolatedHome(unittest.TestCase):
    def setUp(self):
        self._home = tempfile.TemporaryDirectory()
        self.addCleanup(self._home.cleanup)
        from hermes_constants import reset_hermes_home_override, set_hermes_home_override

        self.home = Path(self._home.name)
        token = set_hermes_home_override(self.home)
        self.addCleanup(reset_hermes_home_override, token)
        home_env = patch.dict(os.environ, {"HOME": str(self.home)})
        home_env.start()
        self.addCleanup(home_env.stop)

    def named_dir(self, name):
        path = self.home / name
        path.mkdir(parents=True, exist_ok=True)
        return str(path)

    def root_id(self, path):
        return hashlib.sha256(os.path.realpath(path).encode("utf-8")).hexdigest()


class AgyAccountsConfigTests(IsolatedHome):
    def test_absent_or_empty_accounts_config_preserves_legacy_state(self):
        self.assertIsNone(readers.read_agy_accounts(now=NOW, config={}))
        self.assertIsNone(readers.read_agy_accounts(now=NOW, config=accounts_config({})))
        for empty in ([], (), "", None):
            self.assertIsNone(
                readers.read_agy_accounts(now=NOW, config=accounts_config(empty))
            )
        self.assertIsNone(
            readers.read_agy_accounts(
                now=NOW, config={"plugins": {"entries": {"hermes-agy": {}}}}
            )
        )
        with tempfile.TemporaryDirectory() as tmp:
            state = core.collect(
                now=NOW,
                read={
                    **routed_readers(),
                    "agy": lambda: {
                        "id": "agy",
                        "status": "ok",
                        "observed_at": NOW.isoformat(),
                        "groups": [],
                    },
                },
                read_openrouter=lambda: {"id": "openrouter", "status": "ok", "observed_at": NOW.isoformat(), "spend": {}},
                read_cheaper=offline_cheaper,
                path=Path(tmp) / "state.json",
                cfg={},
            )
        self.assertNotIn("agy_accounts", state)


class ReserveConfigTests(IsolatedHome):
    def test_reserve_validation_matches_selector_strict_bool_and_null(self):
        work_dir = self.named_dir("work")
        pro_dir = self.named_dir("pro")
        config = accounts_config(
            {
                "work": {"gemini_dir": work_dir, "reserve": True},
                "pro": {"gemini_dir": pro_dir, "reserve": False},
            }
        )
        specs = readers._parse_account_specs(readers._accounts_config_raw(config)[1])
        self.assertEqual([spec["id"] for spec in specs], ["work", "pro"])
        for bad in (None, "true", 1, 0, [], {}):
            with self.assertRaises(ValueError):
                readers._parse_account_specs({"work": {"gemini_dir": work_dir, "reserve": bad}})
        with self.assertRaises(ValueError):
            readers._parse_account_specs({"work": {"gemini_dir": work_dir, "bogus": 1}})


class AgyAccountsReadTests(IsolatedHome):
    def test_named_account_reads_status_models_and_usage_once(self):
        root = self.named_dir("work")
        clock = FakeClock(NOW)
        prefix = f"--gemini_dir={root}"
        fake = FakeAgy(
            {
                f"{prefix} login --status": text_proc("Signed in as Account A\n", 0),
                f"{prefix} models": text_proc(MODELS_TEXT, 0),
                f"{prefix} " + " ".join(USAGE_ARGV): completed(envelope(account_groups())),
            },
            clock=clock,
        )
        config = accounts_config(
            {"work": {"label": "Account A", "priority": 1, "gemini_dir": root}}
        )
        with (
            patch("hermes_platform.resolver.core.locate_command", return_value=found()),
            patch("readers.subprocess.run", side_effect=fake),
        ):
            payload = readers.read_agy_accounts(now=NOW, clock=clock, config=config)

        self.assertEqual(payload["schema"], 1)
        self.assertEqual(payload["stale_after_s"], int(pace.DEFAULTS["stale_after_s"]))
        entry = payload["accounts"]["work"]
        self.assertEqual(entry["label"], "Account A")
        self.assertEqual(entry["priority"], 1)
        self.assertEqual(entry["root_id"], self.root_id(root))
        self.assertEqual(entry["status"], "ok")
        self.assertEqual(entry["observed_at"], (NOW + timedelta(seconds=3)).isoformat())
        self.assertEqual(entry["models"], ["gemini-4-neon", "claude-opus-5-5"])
        self.assertEqual(set(entry["pools"]), {"agy-gemini", "agy-3p"})
        gem = entry["pools"]["agy-gemini"]
        self.assertAlmostEqual(gem["weekly_left"], 42.0)
        self.assertAlmostEqual(gem["short_left"], 90.0)
        self.assertEqual(gem["weekly_reset_at"], (NOW + timedelta(hours=84)).isoformat())
        self.assertEqual(gem["short_reset_at"], (NOW + timedelta(hours=2)).isoformat())
        self.assertEqual(gem["health"], "ok")
        self.assertTrue(gem["eligible"])
        self.assertIsInstance(gem["pace"], float)
        p3 = entry["pools"]["agy-3p"]
        self.assertAlmostEqual(p3["weekly_left"], 15.0)
        self.assertAlmostEqual(p3["short_left"], 70.0)
        self.assertEqual(p3["health"], "hot")
        self.assertTrue(p3["eligible"])

        self.assertEqual(
            fake.keys(),
            [
                f"{prefix} login --status",
                f"{prefix} models",
                f"{prefix} " + " ".join(USAGE_ARGV),
            ],
        )
        for args, kwargs in fake.calls:
            self.assertIs(kwargs["stdin"], subprocess.DEVNULL)
            self.assertEqual(kwargs["timeout"], readers.AGY_TIMEOUT_S)
            self.assertIs(kwargs["stdout"], subprocess.PIPE)
            self.assertIs(kwargs["stderr"], subprocess.PIPE)
            self.assertFalse(kwargs.get("shell", False))
        dumped = json.dumps(payload)
        for secret in (root, SECRET_PROSE, SECRET_STDERR, "Gemini 4 Neon", "Signed in as"):
            self.assertNotIn(secret, dumped)

    def test_signed_out_account_is_observed_from_status_only(self):
        root = self.named_dir("work")
        clock = FakeClock(NOW)
        prefix = f"--gemini_dir={root}"
        fake = FakeAgy(
            {
                f"{prefix} login --status": text_proc(
                    "Error: not signed in; run 'agy login' to sign in\n", 1
                ),
            },
            clock=clock,
        )
        config = accounts_config({"work": {"gemini_dir": root}})
        with (
            patch("hermes_platform.resolver.core.locate_command", return_value=found()),
            patch("readers.subprocess.run", side_effect=fake),
        ):
            payload = readers.read_agy_accounts(now=NOW, clock=clock, config=config)
        entry = payload["accounts"]["work"]
        self.assertEqual(entry["status"], "signed_out")
        self.assertEqual(entry["observed_at"], (NOW + timedelta(seconds=1)).isoformat())
        self.assertEqual(entry["pools"], {})
        self.assertNotIn("models", entry)
        self.assertEqual(entry["label"], "work")
        self.assertEqual(entry["priority"], 0)
        self.assertEqual(fake.keys(), [f"{prefix} login --status"])

    def test_status_failure_preserves_same_root_previous_only(self):
        root = self.named_dir("work")
        clock = FakeClock(NOW)
        prefix = f"--gemini_dir={root}"
        previous = {
            "schema": 1,
            "stale_after_s": 7200,
            "accounts": {
                "work": {
                    "label": "Old",
                    "priority": 0,
                    "root_id": self.root_id(root),
                    "status": "ok",
                    "observed_at": (NOW - timedelta(hours=1)).isoformat(),
                    "models": ["gemini-4-neon"],
                    "pools": {
                        "agy-gemini": {
                            "health": "ok",
                            "eligible": True,
                            "weekly_left": 55.0,
                            "short_left": 80.0,
                            "weekly_reset_at": (NOW + timedelta(hours=40)).isoformat(),
                            "short_reset_at": (NOW + timedelta(hours=1)).isoformat(),
                            "pace": 3.5,
                        }
                    },
                }
            },
        }
        fake = FakeAgy(
            {f"{prefix} login --status": text_proc("unexpected crash\n", 2)},
            clock=clock,
        )
        config = accounts_config({"work": {"gemini_dir": root}})
        with (
            patch("hermes_platform.resolver.core.locate_command", return_value=found()),
            patch("readers.subprocess.run", side_effect=fake),
        ):
            payload = readers.read_agy_accounts(
                now=NOW, previous=previous, clock=clock, config=config
            )
        entry = payload["accounts"]["work"]
        self.assertEqual(entry["status"], "failed")
        self.assertEqual(entry["observed_at"], (NOW - timedelta(hours=1)).isoformat())
        self.assertEqual(entry["pools"]["agy-gemini"]["weekly_left"], 55.0)
        self.assertEqual(entry["models"], ["gemini-4-neon"])
        self.assertEqual(entry["label"], "work")
        self.assertEqual(fake.keys(), [f"{prefix} login --status"])
        self.assertNotIn("unexpected crash", json.dumps(payload))

        # A changed root for the same ID must not inherit old pools or timestamp.
        other = self.named_dir("work2")
        previous["accounts"]["work"]["root_id"] = self.root_id(other)
        with (
            patch("hermes_platform.resolver.core.locate_command", return_value=found()),
            patch("readers.subprocess.run", side_effect=fake),
        ):
            moved = readers.read_agy_accounts(
                now=NOW, previous=previous, clock=clock, config=config
            )
        entry = moved["accounts"]["work"]
        self.assertEqual(entry["status"], "failed")
        self.assertIsNone(entry["observed_at"])
        self.assertEqual(entry["pools"], {})
        self.assertNotIn("models", entry)

    def test_one_account_failure_cannot_erase_or_skew_another(self):
        root_a = self.named_dir("a")
        root_b = self.named_dir("b")
        prefix_a = f"--gemini_dir={root_a}"
        prefix_b = f"--gemini_dir={root_b}"

        def timeout(*_args, **_kwargs):
            raise subprocess.TimeoutExpired(cmd="agy", timeout=20)

        fake = FakeAgy(
            {
                f"{prefix_a} login --status": text_proc("Signed in\n", 0),
                f"{prefix_a} models": text_proc(MODELS_TEXT, 0),
                f"{prefix_a} " + " ".join(USAGE_ARGV): timeout,
                f"{prefix_b} login --status": text_proc("Signed in\n", 0),
                f"{prefix_b} models": text_proc(MODELS_TEXT, 0),
                f"{prefix_b} " + " ".join(USAGE_ARGV): completed(envelope(account_groups())),
            },
        )
        config = accounts_config(
            {"a": {"gemini_dir": root_a, "priority": 1}, "b": {"gemini_dir": root_b, "priority": 0}}
        )
        with (
            patch("hermes_platform.resolver.core.locate_command", return_value=found()),
            patch("readers.subprocess.run", side_effect=fake),
        ):
            payload = readers.read_agy_accounts(now=NOW, clock=FakeClock(NOW), config=config)
        self.assertEqual(list(payload["accounts"]), ["a", "b"])
        a = payload["accounts"]["a"]
        b = payload["accounts"]["b"]
        self.assertEqual(a["status"], "failed")
        self.assertIsNone(a["observed_at"])
        self.assertEqual(a["pools"], {})
        self.assertNotIn("models", a)
        self.assertEqual(b["status"], "ok")
        self.assertEqual(b["observed_at"], NOW.isoformat())
        self.assertEqual(b["pools"]["agy-gemini"]["weekly_left"], 42.0)
        self.assertEqual(b["models"], ["gemini-4-neon", "claude-opus-5-5"])
        self.assertEqual(len(fake.calls), 6)
        self.assertTrue(all("--gemini_dir=" in call[0][1] for call in fake.calls))

    def test_default_account_reuses_legacy_usage_without_a_second_spawn(self):
        clock = FakeClock(NOW)
        stored = [
            {
                "name": "Gemini Models",
                "buckets": [
                    {
                        "id": "gemini-weekly",
                        "name": "Week",
                        "window": "weekly",
                        "remaining_fraction": 0.60,
                        "reset_at": (NOW + timedelta(hours=84)).isoformat(),
                    },
                    {
                        "id": "gemini-5h",
                        "name": "Five hours",
                        "window": "5h",
                        "remaining_fraction": 0.80,
                        "reset_at": (NOW + timedelta(hours=2)).isoformat(),
                    },
                ],
            }
        ]
        legacy = {
            "id": "agy",
            "status": "ok",
            "observed_at": (NOW - timedelta(seconds=20)).isoformat(),
            "groups": stored,
        }
        fake = FakeAgy(
            {
                "login --status": text_proc("Signed in\n", 0),
                "models": text_proc(MODELS_TEXT, 0),
            },
            clock=clock,
        )
        config = accounts_config({"default": {"label": "Main", "priority": 0}})
        with (
            patch("hermes_platform.resolver.core.locate_command", return_value=found()),
            patch("readers.subprocess.run", side_effect=fake),
        ):
            payload = readers.read_agy_accounts(
                now=NOW, legacy=legacy, clock=clock, config=config
            )
        entry = payload["accounts"]["default"]
        self.assertEqual(entry["root_id"], "default")
        self.assertEqual(entry["status"], "ok")
        self.assertEqual(entry["observed_at"], (NOW - timedelta(seconds=20)).isoformat())
        self.assertEqual(entry["models"], ["gemini-4-neon", "claude-opus-5-5"])
        self.assertEqual(set(entry["pools"]), {"agy-gemini"})
        self.assertAlmostEqual(entry["pools"]["agy-gemini"]["weekly_left"], 60.0)
        self.assertEqual(fake.keys(), ["login --status", "models"])

    def test_unsupported_flag_and_zero_inference_violation_fail_closed(self):
        root = self.named_dir("work")
        clock = FakeClock(NOW)
        prefix = f"--gemini_dir={root}"
        config = accounts_config({"work": {"gemini_dir": root}})
        # CLI rejects the flag: never retried unflagged.
        fake = FakeAgy(
            {
                f"{prefix} login --status": text_proc(
                    f"flags provided but not defined: -gemini_dir {root}\n", 1
                ),
            },
            clock=clock,
        )
        with (
            patch("hermes_platform.resolver.core.locate_command", return_value=found()),
            patch("readers.subprocess.run", side_effect=fake),
        ):
            payload = readers.read_agy_accounts(now=NOW, clock=clock, config=config)
        self.assertEqual(payload["accounts"]["work"]["status"], "failed")
        self.assertEqual(fake.keys(), [f"{prefix} login --status"])

        # A payload that is not a zero-inference usage result is a failure.
        bad = envelope(account_groups(), num_turns=1)
        fake = FakeAgy(
            {
                f"{prefix} login --status": text_proc("Signed in\n", 0),
                f"{prefix} models": text_proc(MODELS_TEXT, 0),
                f"{prefix} " + " ".join(USAGE_ARGV): completed(bad),
            },
            clock=clock,
        )
        with (
            patch("hermes_platform.resolver.core.locate_command", return_value=found()),
            patch("readers.subprocess.run", side_effect=fake),
        ):
            payload = readers.read_agy_accounts(now=NOW, clock=clock, config=config)
        entry = payload["accounts"]["work"]
        self.assertEqual(entry["status"], "failed")
        self.assertEqual(entry["pools"], {})
        self.assertNotIn("models", entry)
        self.assertNotIn(root, json.dumps(payload))
        self.assertNotIn(SECRET_PROSE, json.dumps(payload))


class AgyAccountsPoolTests(IsolatedHome):
    def read_pools(self, samples, *, cfg=None, root_name="work"):
        root = self.named_dir(root_name)
        clock = FakeClock(NOW)
        prefix = f"--gemini_dir={root}"
        fake = FakeAgy(
            {
                f"{prefix} login --status": text_proc("Signed in\n", 0),
                f"{prefix} models": text_proc(MODELS_TEXT, 0),
                f"{prefix} " + " ".join(USAGE_ARGV): completed(envelope(samples)),
            },
            clock=clock,
        )
        config = accounts_config({root_name: {"gemini_dir": root}})
        with (
            patch("hermes_platform.resolver.core.locate_command", return_value=found()),
            patch("readers.subprocess.run", side_effect=fake),
        ):
            payload = readers.read_agy_accounts(now=NOW, clock=clock, cfg=cfg, config=config)
        return payload["accounts"][root_name]

    def test_remaining_percentages_keep_zero_near_zero_and_unknown_distinct(self):
        samples = account_groups(gem_rem=1e-12, gem_5h=0.90, p3_rem=0.0, p3_5h=0.0)
        entry = self.read_pools(samples)
        gem = entry["pools"]["agy-gemini"]
        p3 = entry["pools"]["agy-3p"]
        self.assertGreater(gem["weekly_left"], 0.0)
        self.assertNotEqual(gem["weekly_left"], 0.0)
        self.assertEqual(gem["short_left"], 90.0)
        self.assertEqual(p3["weekly_left"], 0.0)
        self.assertEqual(p3["short_left"], 0.0)
        self.assertEqual(p3["health"], "exhausted")
        self.assertFalse(p3["eligible"])
        self.assertEqual(gem["health"], "hot")
        self.assertTrue(gem["eligible"])

        entry = self.read_pools(account_groups(gem_rem=0.5, gem_5h=1e-12), root_name="near")
        gem = entry["pools"]["agy-gemini"]
        self.assertGreater(gem["short_left"], 0.0)
        self.assertNotEqual(gem["short_left"], 0.0)
        self.assertEqual(gem["health"], "benched")
        self.assertFalse(gem["eligible"])

        unknown = account_groups(gem_rem=True, gem_5h="0", p3_rem=None, p3_5h=False)
        entry = self.read_pools(unknown, root_name="unknown")
        gem = entry["pools"]["agy-gemini"]
        p3 = entry["pools"]["agy-3p"]
        self.assertIsNone(gem["weekly_left"])
        self.assertNotEqual(gem["weekly_left"], 0)
        self.assertIsNone(gem["short_left"])
        self.assertIsNone(gem["pace"])
        self.assertFalse(gem["eligible"])
        self.assertIsNone(p3["weekly_left"])
        self.assertIsNone(p3["short_left"])
        self.assertEqual(p3["health"], "error")

    def test_reset_in_past_is_unknown_not_exhausted(self):
        samples = account_groups(
            gem_rem=0.0,
            gem_reset_h=-1.0,
            gem_5h=0.0,
            gem_5h_h=-0.5,
            p3_rem=0.5,
            p3_reset_h=84.0,
            p3_5h=0.0,
            p3_5h_h=-0.5,
        )
        entry = self.read_pools(samples, root_name="reset")
        gem = entry["pools"]["agy-gemini"]
        self.assertIsNone(gem["weekly_left"])
        self.assertIsNone(gem["weekly_reset_at"])
        self.assertIsNone(gem["short_left"])
        self.assertIsNone(gem["short_reset_at"])
        self.assertIsNone(gem["pace"])
        self.assertFalse(gem["eligible"])
        self.assertNotEqual(gem["health"], "exhausted")
        p3 = entry["pools"]["agy-3p"]
        self.assertEqual(p3["weekly_left"], 50.0)
        self.assertIsNone(p3["short_left"])
        self.assertEqual(p3["health"], "ok")
        self.assertTrue(p3["eligible"])

    def test_missing_reset_preserves_remaining_without_inventing_pace_or_eligibility(self):
        samples = account_groups(gem_rem=1.0, gem_5h=0.9, p3_rem=0.5, p3_5h=0.9)
        for group in samples:
            for bucket in group["buckets"]:
                if bucket["window"] == "weekly":
                    bucket.pop("reset_time", None)
        entry = self.read_pools(samples, root_name="noreset")
        gem = entry["pools"]["agy-gemini"]
        self.assertEqual(gem["weekly_left"], 100.0)
        self.assertIsNone(gem["weekly_reset_at"])
        self.assertEqual(gem["pace"], 0.0)
        self.assertEqual(gem["health"], "ok")
        self.assertTrue(gem["eligible"])
        p3 = entry["pools"]["agy-3p"]
        self.assertEqual(p3["weekly_left"], 50.0)
        self.assertIsNone(p3["weekly_reset_at"])
        self.assertIsNone(p3["pace"])
        self.assertFalse(p3["eligible"])
        self.assertEqual(p3["health"], "error")

    def test_zero_weekly_without_reset_is_preserved_but_not_eligible(self):
        samples = account_groups(gem_rem=0.0, gem_5h=0.5, p3_rem=0.0, p3_5h=0.5)
        for group in samples:
            for bucket in group["buckets"]:
                if bucket["window"] == "weekly":
                    bucket.pop("reset_time", None)
        entry = self.read_pools(samples, root_name="zeronoreset")
        self.assertEqual(entry["status"], "ok")
        for pool_id in ("agy-gemini", "agy-3p"):
            pool = entry["pools"][pool_id]
            self.assertEqual(pool["weekly_left"], 0.0)
            self.assertIsNotNone(pool["weekly_left"])
            self.assertIsNone(pool["weekly_reset_at"])
            self.assertIsNone(pool["pace"])
            self.assertFalse(pool["eligible"])
            self.assertEqual(pool["health"], "error")
            self.assertEqual(pool["short_left"], 50.0)
            self.assertIsNotNone(pool["short_reset_at"])

    def test_unknown_weekly_without_reset_stays_unknown(self):
        samples = account_groups(gem_rem=None, gem_5h=0.5, p3_rem=True, p3_5h=0.5)
        for group in samples:
            for bucket in group["buckets"]:
                if bucket["window"] == "weekly":
                    bucket.pop("reset_time", None)
        entry = self.read_pools(samples, root_name="unknownnoreset")
        for pool_id in ("agy-gemini", "agy-3p"):
            pool = entry["pools"][pool_id]
            self.assertIsNone(pool["weekly_left"])
            self.assertIsNone(pool["weekly_reset_at"])
            self.assertIsNone(pool["pace"])
            self.assertFalse(pool["eligible"])
            self.assertEqual(pool["health"], "error")

    def test_health_and_eligible_follow_existing_pool_pacing(self):
        entry = self.read_pools(account_groups(gem_5h=0.02), root_name="benched")
        self.assertEqual(entry["pools"]["agy-gemini"]["health"], "benched")
        self.assertFalse(entry["pools"]["agy-gemini"]["eligible"])
        entry = self.read_pools(account_groups(gem_5h=0.10), root_name="warn")
        self.assertEqual(entry["pools"]["agy-gemini"]["health"], "hot")
        self.assertTrue(entry["pools"]["agy-gemini"]["eligible"])
        entry = self.read_pools(account_groups(), root_name="pace")
        gem = entry["pools"]["agy-gemini"]
        expected = pace.window_pace(
            100.0 - 42.0, NOW + timedelta(hours=84), NOW, period_s=pace.WEEK_S, reserve=0.0
        )["p_points"]
        self.assertEqual(gem["pace"], expected)

        entry = self.read_pools(
            account_groups(), cfg={"reserve": {"agy-gemini": 0.5}}, root_name="reserve"
        )
        gem = entry["pools"]["agy-gemini"]
        self.assertEqual(gem["health"], "manual")
        self.assertTrue(gem["eligible"])

    def test_missing_groups_omit_pools_and_argon_never_maps(self):
        entry = self.read_pools(account_groups(include_3p=False), root_name="gem")
        self.assertEqual(set(entry["pools"]), {"agy-gemini"})
        entry = self.read_pools(account_groups(include_gemini=False), root_name="p3")
        self.assertEqual(set(entry["pools"]), {"agy-3p"})
        argon = [
            {
                "name": "Gemini 4 Argon",
                "buckets": [
                    {
                        "id": "argon-weekly",
                        "name": "Week",
                        "window": "weekly",
                        "remaining_fraction": 0.5,
                        "reset_time": (NOW + timedelta(hours=84)).isoformat(),
                    }
                ],
            }
        ]
        entry = self.read_pools(argon, root_name="argon")
        self.assertEqual(entry["status"], "ok")
        self.assertEqual(entry["pools"], {})

    def test_weekly_selection_skips_an_invalid_fraction_like_assess(self):
        samples = [
            {
                "name": "Gemini Models",
                "buckets": [
                    {"id": "gemini-weekly", "name": "Bad", "window": "weekly",
                     "remaining_fraction": True,
                     "reset_time": (NOW + timedelta(hours=84)).isoformat()},
                    {"id": "gemini-weekly-2", "name": "Week", "window": "weekly",
                     "remaining_fraction": 0.5,
                     "reset_time": (NOW + timedelta(hours=84)).isoformat()},
                ],
            }
        ]
        entry = self.read_pools(samples, root_name="twoweek")
        self.assertEqual(entry["pools"]["agy-gemini"]["weekly_left"], 50.0)
        self.assertEqual(entry["pools"]["agy-gemini"]["health"], "ok")
        self.assertTrue(entry["pools"]["agy-gemini"]["eligible"])

    def test_models_failures_omit_models_but_keep_quota(self):
        root = self.named_dir("m")
        clock = FakeClock(NOW)
        prefix = f"--gemini_dir={root}"
        config = accounts_config({"m": {"gemini_dir": root}})
        for models_response in (
            text_proc("models exploded\n", 2),
            subprocess.TimeoutExpired(cmd="agy", timeout=20),
            text_proc("", 0),
            text_proc("only prose without tabs\n", 0),
        ):
            fake = FakeAgy(
                {
                    f"{prefix} login --status": text_proc("Signed in\n", 0),
                    f"{prefix} models": models_response,
                    f"{prefix} " + " ".join(USAGE_ARGV): completed(envelope(account_groups())),
                },
                clock=clock,
            )
            with (
                patch("hermes_platform.resolver.core.locate_command", return_value=found()),
                patch("readers.subprocess.run", side_effect=fake),
            ):
                payload = readers.read_agy_accounts(now=NOW, clock=clock, config=config)
            entry = payload["accounts"]["m"]
            self.assertEqual(entry["status"], "ok")
            self.assertNotIn("models", entry)
            self.assertEqual(entry["pools"]["agy-gemini"]["weekly_left"], 42.0)

        parsed = readers._parse_agy_models(
            "gemini-4-neon-xhigh\tNeon X\nGEMINI-4-NEON-HIGH\tNeon H\n"
            "claude-opus-5-5-medium\tOpus\nbad id!\tBad\nno-tab-line\n"
        )
        self.assertEqual(parsed, ["gemini-4-neon", "claude-opus-5-5"])
        parsed = readers._parse_agy_models("gemini-4-neon\tNeon\n")
        self.assertEqual(parsed, ["gemini-4-neon"])


class AgyAccountsValidationTests(IsolatedHome):
    def assert_no_spawn(self, payload):
        self.assertEqual(payload["schema"], 1)

    def test_invalid_config_never_spawns_and_stays_present(self):
        def no_spawn(*_args, **_kwargs):
            raise AssertionError("invalid configuration must not spawn agy")

        dupe_dir = self.named_dir("dupe")
        dupe_link = self.home / "dupe-link"
        dupe_link.symlink_to(dupe_dir)
        default_root = self.home / ".gemini"
        default_root.mkdir()
        good_dir = self.named_dir("good")
        bad_accounts = {
            "Bad ID": {"gemini_dir": str(self.named_dir("badid"))},
            "relative": {"gemini_dir": "relative/path"},
            "tilde": {"gemini_dir": "~/agy-work"},
            "no_dir": {"label": "X"},
            "not_object": "nope",
            "extra_key": {"gemini_dir": str(self.named_dir("extra")), "bogus": 1},
            "bad_priority": {"gemini_dir": str(self.named_dir("prio")), "priority": -1},
            "bool_priority": {"gemini_dir": str(good_dir), "priority": True},
            "float_priority": {"gemini_dir": str(self.named_dir("fprio")), "priority": 1.5},
            "default": {"gemini_dir": str(self.named_dir("deflt"))},
            "default_empty": {"gemini_dir": ""},
            "bad_label": {"gemini_dir": str(self.named_dir("lbl")), "label": "a@b.com"},
            "long_label": {"gemini_dir": str(self.named_dir("lbl2")), "label": "x" * 65},
            "home_default": {"gemini_dir": str(default_root)},
        }
        cases = [
            {"good": {"gemini_dir": good_dir}, account_id: bad_spec}
            for account_id, bad_spec in bad_accounts.items()
        ]
        cases.append({"dupe_one": {"gemini_dir": dupe_dir}, "dupe_two": {"gemini_dir": str(dupe_link)}})
        for accounts in cases:
            with (
                patch("hermes_platform.resolver.core.locate_command", return_value=found()),
                patch("readers.subprocess.run", side_effect=no_spawn),
            ):
                payload = readers.read_agy_accounts(now=NOW, config=accounts_config(accounts))
            self.assertIsNotNone(payload)
            self.assertEqual(payload["schema"], 1)
            self.assertEqual(payload["accounts"], {})

    def test_valid_default_and_trimmed_label_config(self):
        config = accounts_config(
            {"default": {"label": "  Main  ", "priority": 0, "gemini_dir": None}}
        )
        specs = readers._parse_account_specs(
            readers._accounts_config_raw(config)[1]
        )
        self.assertEqual(specs[0]["id"], "default")
        self.assertEqual(specs[0]["label"], "Main")

    def test_invalid_top_level_accounts_block_stays_present(self):
        def no_spawn(*_args, **_kwargs):
            raise AssertionError("must not spawn")

        for bad in ("not-a-map", ["a"], 3, True):
            config = accounts_config(bad)
            with (
                patch("hermes_platform.resolver.core.locate_command", return_value=found()),
                patch("readers.subprocess.run", side_effect=no_spawn),
            ):
                payload = readers.read_agy_accounts(now=NOW, config=config)
            self.assertIsNotNone(payload)
            self.assertEqual(payload["schema"], 1)
            self.assertEqual(payload["accounts"], {})
        for config in (
            {"plugins": {"entries": {"hermes-agy": "oops"}}},
            {"plugins": {"entries": {"hermes-agy": {"config": "oops"}}}},
            {
                "plugins": {
                    "entries": {
                        "hermes-agy": {
                            "config": "oops",
                            "accounts": {"work": {"gemini_dir": str(self.named_dir("nested"))}},
                        }
                    }
                }
            },
            accounts_config({"NOPE": {"gemini_dir": str(self.named_dir("nope"))}}),
        ):
            with (
                patch("hermes_platform.resolver.core.locate_command", return_value=found()),
                patch("readers.subprocess.run", side_effect=no_spawn),
            ):
                payload = readers.read_agy_accounts(now=NOW, config=config)
            self.assertIsNotNone(payload)
            self.assertEqual(payload["accounts"], {})

    def test_labels_are_short_public_aliases_never_emails(self):
        config = accounts_config(
            {
                "one": {"label": "a@b.com", "gemini_dir": "/tmp/x"},
            }
        )
        with self.assertRaises(ValueError):
            readers._parse_account_specs(readers._accounts_config_raw(config)[1])

    def test_tilde_and_parser_bug_stay_failed_or_present_never_legacy(self):
        config = accounts_config({"work": {"gemini_dir": "~/agy-work"}})
        with patch(
            "readers.subprocess.run",
            side_effect=AssertionError("tilde is not an absolute directory"),
        ):
            payload = readers.read_agy_accounts(now=NOW, config=config)
        self.assertIsNotNone(payload)
        self.assertEqual(payload["accounts"], {})

        config = accounts_config({"work": {"gemini_dir": str(self.named_dir("work"))}})
        with patch(
            "readers._parse_account_specs", side_effect=RuntimeError("bug")
        ):
            payload = readers.read_agy_accounts(now=NOW, config=config)
        self.assertIsNotNone(payload)
        self.assertEqual(payload["schema"], 1)
        self.assertEqual(payload["accounts"], {})

    def test_default_account_signed_out_and_failed_legacy_paths(self):
        clock = FakeClock(NOW)
        config = accounts_config({"default": {"label": "Main"}})
        full_legacy = {
            "id": "agy", "status": "ok", "observed_at": NOW.isoformat(),
            "groups": [
                {"name": "Gemini Models", "buckets": [
                    {"id": "gemini-weekly", "name": "Week", "window": "weekly",
                     "remaining_fraction": 0.5, "reset_at": (NOW + timedelta(hours=84)).isoformat()},
                ]}
            ],
        }
        fake = FakeAgy(
            {"login --status": text_proc("Error: not signed in\n", 1)}, clock=clock
        )
        with (
            patch("hermes_platform.resolver.core.locate_command", return_value=found()),
            patch("readers.subprocess.run", side_effect=fake),
        ):
            payload = readers.read_agy_accounts(
                now=NOW, legacy=full_legacy, clock=clock, config=config
            )
        entry = payload["accounts"]["default"]
        self.assertEqual(entry["status"], "signed_out")
        self.assertEqual(entry["pools"], {})
        self.assertNotIn("models", entry)
        self.assertEqual(fake.keys(), ["login --status"])

        fake = FakeAgy(
            {"login --status": text_proc("Signed in\n", 0),
             "models": text_proc(MODELS_TEXT, 0)},
            clock=clock,
        )
        previous = {"accounts": {"default": {
            "label": "Main", "priority": 0, "root_id": "default", "status": "ok",
            "observed_at": (NOW - timedelta(minutes=30)).isoformat(),
            "models": ["gemini-4-neon"],
            "pools": {"agy-gemini": {"health": "ok", "eligible": True, "weekly_left": 50.0}},
        }}}
        with (
            patch("hermes_platform.resolver.core.locate_command", return_value=found()),
            patch("readers.subprocess.run", side_effect=fake),
        ):
            payload = readers.read_agy_accounts(
                now=NOW, legacy={"status": "failed"}, previous=previous,
                clock=clock, config=config,
            )
        entry = payload["accounts"]["default"]
        self.assertEqual(entry["status"], "failed")
        self.assertEqual(entry["observed_at"], (NOW - timedelta(minutes=30)).isoformat())
        self.assertEqual(entry["pools"]["agy-gemini"]["weekly_left"], 50.0)

    def test_missing_executable_fails_every_account_without_spawn(self):
        root = self.named_dir("work")
        config = accounts_config({"work": {"gemini_dir": root}})
        with (
            patch("hermes_platform.resolver.core.locate_command", return_value=missing()),
            patch(
                "readers.subprocess.run",
                side_effect=AssertionError("must not spawn when agy is missing"),
            ),
        ):
            payload = readers.read_agy_accounts(now=NOW, config=config)
        self.assertEqual(payload["accounts"]["work"]["status"], "failed")
        self.assertIsNone(payload["accounts"]["work"]["observed_at"])

    def test_future_dated_previous_state_is_dropped_on_failure(self):
        root = self.named_dir("work")
        prefix = f"--gemini_dir={root}"
        previous = {
            "accounts": {
                "work": {
                    "label": "Work", "priority": 0, "root_id": self.root_id(root),
                    "status": "ok",
                    "observed_at": (NOW + timedelta(hours=2)).isoformat(),
                    "models": ["gemini-4-neon"],
                    "pools": {"agy-gemini": {"health": "ok", "eligible": True, "weekly_left": 90.0}},
                }
            }
        }
        fake = FakeAgy(
            {f"{prefix} login --status": text_proc("crash\n", 2)}, clock=FakeClock(NOW)
        )
        config = accounts_config({"work": {"gemini_dir": root}})
        with (
            patch("hermes_platform.resolver.core.locate_command", return_value=found()),
            patch("readers.subprocess.run", side_effect=fake),
        ):
            payload = readers.read_agy_accounts(
                now=NOW, previous=previous, clock=FakeClock(NOW), config=config
            )
        entry = payload["accounts"]["work"]
        self.assertEqual(entry["status"], "failed")
        self.assertIsNone(entry["observed_at"])
        self.assertEqual(entry["pools"], {})
        self.assertNotIn("models", entry)


class AgyAccountsCollectTests(IsolatedHome):
    def test_collect_writes_agy_accounts_only_when_configured(self):
        root = self.named_dir("work")
        config = accounts_config({"work": {"gemini_dir": root}})
        clock = FakeClock(NOW)
        prefix = f"--gemini_dir={root}"
        fake = FakeAgy(
            {
                f"{prefix} login --status": text_proc("Signed in\n", 0),
                f"{prefix} models": text_proc(MODELS_TEXT, 0),
                f"{prefix} " + " ".join(USAGE_ARGV): completed(envelope(account_groups())),
            },
            clock=clock,
        )
        agy_legacy = {
            "id": "agy", "status": "ok", "observed_at": NOW.isoformat(),
            "groups": [
                {
                    "name": "Gemini Models",
                    "buckets": [
                        {"id": "gemini-weekly", "name": "Week", "window": "weekly",
                         "remaining_fraction": 0.42, "reset_at": (NOW + timedelta(hours=84)).isoformat()},
                    ],
                }
            ],
        }
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "state.json"
            with (
                patch("readers._load_root_config", return_value=config),
                patch("hermes_platform.resolver.core.locate_command", return_value=found()),
                patch("readers.subprocess.run", side_effect=fake),
            ):
                state = core.collect(
                    now=NOW,
                    read={**routed_readers(), "agy": lambda: agy_legacy},
                    read_openrouter=lambda: {"id": "openrouter", "status": "ok",
                                             "observed_at": NOW.isoformat(), "spend": {}},
                    read_cheaper=offline_cheaper,
                    path=path,
                    cfg={},
                )
            saved = json.loads(path.read_text(encoding="utf-8-sig"))
        self.assertIn("agy_accounts", state)
        self.assertEqual(saved["agy_accounts"], state["agy_accounts"])
        self.assertEqual(state["agy_accounts"]["schema"], 1)
        self.assertEqual(state["agy_accounts"]["stale_after_s"], int(pace.DEFAULTS["stale_after_s"]))
        self.assertEqual(state["agy_accounts"]["accounts"]["work"]["status"], "ok")
        # Legacy single-login state and scores remain unchanged.
        self.assertIn("agy-gemini", state["scores"])
        self.assertEqual(state["subscriptions"]["agy"]["status"], "ok")
        self.assertEqual(set(state["scores"]), {"claude", "codex", "supergrok", "agy-gemini", "agy-3p"})

    def test_collect_passes_previous_accounts_back_and_survives_a_reader_bug(self):
        calls = []

        def fake_accounts(**kwargs):
            calls.append(kwargs)
            if len(calls) == 1:
                return {"schema": 1, "stale_after_s": 7200,
                        "accounts": {"work": {"label": "Work", "priority": 0, "root_id": "r",
                                              "status": "ok", "observed_at": NOW.isoformat(), "pools": {}}}}
            raise RuntimeError("reader bug")

        orr = lambda: {"id": "openrouter", "status": "ok", "observed_at": NOW.isoformat(), "spend": {}}
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "state.json"
            first = core.collect(
                now=NOW,
                read={**routed_readers(), "agy": lambda: {"id": "agy", "status": "failed",
                                                          "attempted_at": NOW.isoformat(), "error": "x"}},
                read_openrouter=orr,
                read_cheaper=offline_cheaper,
                read_agy_accounts=fake_accounts,
                path=path,
                cfg={},
            )
            second = core.collect(
                now=NOW + timedelta(minutes=15),
                read={**routed_readers(), "agy": lambda: {"id": "agy", "status": "failed",
                                                          "attempted_at": NOW.isoformat(), "error": "x"}},
                read_openrouter=orr,
                read_cheaper=offline_cheaper,
                read_agy_accounts=fake_accounts,
                path=path,
                cfg={},
            )
        self.assertIsNone(calls[0].get("previous"))
        self.assertEqual(calls[1]["previous"], first["agy_accounts"])
        self.assertIn("agy_accounts", first)
        self.assertNotIn("agy_accounts", second)
        self.assertEqual(second["subscriptions"]["agy"]["status"], "failed")

    def test_configured_stale_after_override_reaches_projection(self):
        root = self.named_dir("work")
        config = accounts_config({"work": {"gemini_dir": root}})
        prefix = f"--gemini_dir={root}"
        fake = FakeAgy(
            {
                f"{prefix} login --status": text_proc("Signed in\n", 0),
                f"{prefix} models": text_proc(MODELS_TEXT, 0),
                f"{prefix} " + " ".join(USAGE_ARGV): completed(envelope(account_groups())),
            },
            clock=FakeClock(NOW),
        )
        with (
            patch("readers._load_root_config", return_value=config),
            patch("hermes_platform.resolver.core.locate_command", return_value=found()),
            patch("readers.subprocess.run", side_effect=fake),
        ):
            payload = readers.read_agy_accounts(
                now=NOW, cfg={"stale_after_s": 300}, config=config, clock=FakeClock(NOW)
            )
        self.assertEqual(payload["stale_after_s"], 300)


def stage_of(args):
    if "login" in args:
        return "status"
    if args and args[-1] == "models":
        return "models"
    return "usage"


class AgyAccountsConcurrencyTests(IsolatedHome):
    def test_independent_roots_progress_concurrently_and_keep_config_order(self):
        root_a = self.named_dir("a")
        root_b = self.named_dir("b")
        barriers = {stage: threading.Barrier(2) for stage in ("status", "models", "usage")}
        lock = threading.Lock()
        sequences = {"a": [], "b": []}
        b_usage_done = threading.Event()

        def handler(root_name):
            def respond(args, _kwargs):
                stage = stage_of(args)
                with lock:
                    sequences[root_name].append(stage)
                barriers[stage].wait(timeout=3)
                if stage == "usage":
                    if root_name == "b":
                        b_usage_done.set()
                    else:
                        b_usage_done.wait(timeout=3)
                    return completed(envelope(account_groups(now=NOW)))
                if stage == "models":
                    return text_proc(MODELS_TEXT, 0)
                return text_proc("Signed in\n", 0)
            return respond

        responses = {}
        for root_name, root in (("a", root_a), ("b", root_b)):
            prefix = f"--gemini_dir={root}"
            responses[f"{prefix} login --status"] = handler(root_name)
            responses[f"{prefix} models"] = handler(root_name)
            responses[f"{prefix} " + " ".join(USAGE_ARGV)] = handler(root_name)
        fake = FakeAgy(responses)
        config = accounts_config(
            {"a": {"gemini_dir": root_a, "priority": 0}, "b": {"gemini_dir": root_b, "priority": 1}}
        )
        with (
            patch("hermes_platform.resolver.core.locate_command", return_value=found()),
            patch("readers.subprocess.run", side_effect=fake),
        ):
            payload = readers.read_agy_accounts(now=NOW, clock=FakeClock(NOW), config=config)
        self.assertEqual(list(payload["accounts"]), ["a", "b"])
        self.assertEqual(payload["accounts"]["a"]["status"], "ok")
        self.assertEqual(payload["accounts"]["b"]["status"], "ok")
        self.assertEqual(sequences["a"], ["status", "models", "usage"])
        self.assertEqual(sequences["b"], ["status", "models", "usage"])
        self.assertEqual(payload["accounts"]["a"]["pools"]["agy-gemini"]["weekly_left"], 42.0)
        self.assertEqual(payload["accounts"]["b"]["pools"]["agy-gemini"]["weekly_left"], 42.0)

    def test_concurrent_failure_is_isolated_per_root(self):
        root_a = self.named_dir("a")
        root_b = self.named_dir("b")
        barrier = threading.Barrier(2)

        def status_ok(_args, _kwargs):
            barrier.wait(timeout=3)
            return text_proc("Signed in\n", 0)

        def models_ok(_args, _kwargs):
            barrier.wait(timeout=3)
            return text_proc(MODELS_TEXT, 0)

        def usage_a(_args, _kwargs):
            barrier.wait(timeout=3)
            raise subprocess.TimeoutExpired(cmd="agy", timeout=20)

        def usage_b(_args, _kwargs):
            barrier.wait(timeout=3)
            return completed(envelope(account_groups()))

        responses = {}
        for prefix in (f"--gemini_dir={root_a}", f"--gemini_dir={root_b}"):
            responses[f"{prefix} login --status"] = status_ok
            responses[f"{prefix} models"] = models_ok
        responses[f"--gemini_dir={root_a} " + " ".join(USAGE_ARGV)] = usage_a
        responses[f"--gemini_dir={root_b} " + " ".join(USAGE_ARGV)] = usage_b
        fake = FakeAgy(responses)
        config = accounts_config(
            {"a": {"gemini_dir": root_a}, "b": {"gemini_dir": root_b}}
        )
        with (
            patch("hermes_platform.resolver.core.locate_command", return_value=found()),
            patch("readers.subprocess.run", side_effect=fake),
        ):
            payload = readers.read_agy_accounts(now=NOW, clock=FakeClock(NOW), config=config)
        self.assertEqual(list(payload["accounts"]), ["a", "b"])
        a = payload["accounts"]["a"]
        b = payload["accounts"]["b"]
        self.assertEqual(a["status"], "failed")
        self.assertIsNone(a["observed_at"])
        self.assertEqual(a["pools"], {})
        self.assertEqual(b["status"], "ok")
        self.assertEqual(b["observed_at"], NOW.isoformat())
        self.assertEqual(b["pools"]["agy-gemini"]["weekly_left"], 42.0)
        self.assertEqual(len(fake.calls), 6)

    def test_worker_bound_is_fixed_and_has_no_account_cutoff(self):
        self.assertEqual(readers._account_worker_count(1), 1)
        self.assertEqual(readers._account_worker_count(2), 2)
        self.assertGreaterEqual(readers._ACCOUNT_WORKERS, 2)
        self.assertEqual(
            readers._account_worker_count(readers._ACCOUNT_WORKERS),
            readers._ACCOUNT_WORKERS,
        )
        self.assertEqual(
            readers._account_worker_count(readers._ACCOUNT_WORKERS + 6),
            readers._ACCOUNT_WORKERS,
        )
        roots = [self.named_dir(f"acct{i}") for i in range(6)]
        responses = {}
        for index, root in enumerate(roots):
            prefix = f"--gemini_dir={root}"
            responses[f"{prefix} login --status"] = text_proc("Signed in\n", 0)
            responses[f"{prefix} models"] = text_proc(f"gemini-4-neon-high\tNeon {index}\n", 0)
            responses[f"{prefix} " + " ".join(USAGE_ARGV)] = completed(
                envelope(
                    account_groups(
                        gem_rem=round(0.1 * (index + 1), 2),
                        p3_rem=round(0.08 * (index + 1), 2),
                    )
                )
            )
        fake = FakeAgy(responses)
        config = accounts_config(
            {f"acct{index}": {"gemini_dir": root, "priority": index} for index, root in enumerate(roots)}
        )
        with (
            patch("hermes_platform.resolver.core.locate_command", return_value=found()),
            patch("readers.subprocess.run", side_effect=fake),
        ):
            payload = readers.read_agy_accounts(now=NOW, clock=FakeClock(NOW), config=config)
        self.assertEqual(list(payload["accounts"]), [f"acct{i}" for i in range(6)])
        for index in range(6):
            entry = payload["accounts"][f"acct{index}"]
            self.assertEqual(entry["status"], "ok")
            self.assertEqual(entry["priority"], index)
            self.assertAlmostEqual(
                entry["pools"]["agy-gemini"]["weekly_left"], round(10.0 * (index + 1), 6)
            )
        self.assertEqual(len(fake.calls), 18)

    def test_thread_pool_uses_bounded_workers_for_all_accounts(self):
        roots = [self.named_dir(f"spy{i}") for i in range(6)]
        responses = {}
        for index, root in enumerate(roots):
            prefix = f"--gemini_dir={root}"
            responses[f"{prefix} login --status"] = text_proc("Signed in\n", 0)
            responses[f"{prefix} models"] = text_proc("gemini-4-neon-high\tNeon\n", 0)
            responses[f"{prefix} " + " ".join(USAGE_ARGV)] = completed(envelope(account_groups()))
        created = []
        real_pool = ThreadPoolExecutor

        class SpyPool(real_pool):
            def __init__(self, max_workers=None, **kwargs):
                created.append(max_workers)
                super().__init__(max_workers=max_workers, **kwargs)

        fake = FakeAgy(responses)
        config = accounts_config(
            {f"spy{index}": {"gemini_dir": root} for index, root in enumerate(roots)}
        )
        with (
            patch("hermes_platform.resolver.core.locate_command", return_value=found()),
            patch("readers.subprocess.run", side_effect=fake),
            patch("readers.ThreadPoolExecutor", SpyPool),
        ):
            payload = readers.read_agy_accounts(now=NOW, clock=FakeClock(NOW), config=config)
        self.assertEqual(created, [readers._ACCOUNT_WORKERS])
        self.assertEqual(list(payload["accounts"]), [f"spy{i}" for i in range(6)])
        self.assertTrue(all(entry["status"] == "ok" for entry in payload["accounts"].values()))
        self.assertEqual(len(fake.calls), 18)


if __name__ == "__main__":
    unittest.main()