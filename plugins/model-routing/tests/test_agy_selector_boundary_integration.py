"""Paired selector-boundary check for DER-1041 (requires an agy checkout).

Explicitly configured integration test: ordinary Core discovery skips it unless
``HERMES_AGY_SELECTOR_DIR`` points at an ``agy`` plugin checkout containing
``login_accounts.py``. It never assumes a sibling repository path.
"""

import importlib.util
import json
import os
import sys
import types
import unittest
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import readers
from test_agy_accounts import (
    MODELS_TEXT,
    NOW,
    USAGE_ARGV,
    FakeAgy,
    FakeClock,
    IsolatedHome,
    account_groups,
    accounts_config,
    completed,
    envelope,
    found,
    text_proc,
)

_SELECTOR_DIR = os.environ.get("HERMES_AGY_SELECTOR_DIR", "").strip()
_SELECTOR_MODULE = None


def _load_selector_module(selector_dir):
    global _SELECTOR_MODULE
    if _SELECTOR_MODULE is not None:
        return _SELECTOR_MODULE
    agy_dir = Path(selector_dir).expanduser().resolve()
    if not agy_dir.is_dir():
        raise FileNotFoundError(
            f"HERMES_AGY_SELECTOR_DIR is not a directory: {selector_dir}"
        )
    package_name = "_paired_agy_selector"
    package = types.ModuleType(package_name)
    package.__path__ = [str(agy_dir)]
    sys.modules[package_name] = package
    for name in ("errors", "model_catalog", "login_accounts"):
        spec = importlib.util.spec_from_file_location(
            f"{package_name}.{name}", agy_dir / f"{name}.py"
        )
        module = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = module
        spec.loader.exec_module(module)
    _SELECTOR_MODULE = sys.modules[f"{package_name}.login_accounts"]
    return _SELECTOR_MODULE


@unittest.skipUnless(
    _SELECTOR_DIR,
    "paired integration test: set HERMES_AGY_SELECTOR_DIR to an agy plugin checkout",
)
class AgyAccountsSelectorBoundaryTests(IsolatedHome):
    def _fake_account_responses(self, prefix, samples):
        return {
            f"{prefix} login --status": text_proc("Signed in\n", 0),
            f"{prefix} models": text_proc(MODELS_TEXT, 0),
            f"{prefix} " + " ".join(USAGE_ARGV): completed(envelope(samples)),
        }

    def _legacy_groups(self, weekly_rem, short_rem=0.9):
        return [
            {
                "name": "Gemini Models",
                "buckets": [
                    {
                        "id": "gemini-weekly",
                        "name": "Week",
                        "window": "weekly",
                        "remaining_fraction": weekly_rem,
                        "reset_at": (NOW + timedelta(hours=84)).isoformat(),
                    },
                    {
                        "id": "gemini-5h",
                        "name": "Five hours",
                        "window": "5h",
                        "remaining_fraction": short_rem,
                        "reset_at": (NOW + timedelta(hours=2)).isoformat(),
                    },
                ],
            }
        ]

    def test_reserve_true_excluded_from_auto_ranking_even_when_primary_exhausted_and_grant_selects_reserve(self):
        pro_dir = self.named_dir("pro")
        clock = FakeClock(NOW)
        pro_prefix = f"--gemini_dir={pro_dir}"
        fake = FakeAgy(
            {
                "login --status": text_proc("Signed in\n", 0),
                "models": text_proc(MODELS_TEXT, 0),
                **self._fake_account_responses(
                    pro_prefix, account_groups(gem_rem=0.8, gem_5h=0.9, include_3p=False)
                ),
            },
            clock=clock,
        )
        legacy = {
            "id": "agy",
            "status": "ok",
            "observed_at": (NOW - timedelta(seconds=20)).isoformat(),
            "groups": self._legacy_groups(0.0),
        }
        config = accounts_config(
            {
                "default": {"label": "Main", "priority": 0},
                "pro": {"label": "Pro", "priority": 1, "gemini_dir": pro_dir, "reserve": True},
            }
        )
        with (
            patch("hermes_platform.resolver.core.locate_command", return_value=found()),
            patch("readers.subprocess.run", side_effect=fake),
        ):
            payload = readers.read_agy_accounts(now=NOW, legacy=legacy, clock=clock, config=config)
        self.assertEqual(set(payload["accounts"]), {"default", "pro"})
        for entry in payload["accounts"].values():
            self.assertEqual(
                set(entry),
                {"label", "priority", "root_id", "status", "observed_at", "pools", "models"},
            )
            self.assertNotIn("reserve", entry)
            self.assertNotIn("grant", entry)
            self.assertNotIn("credential", entry)
            self.assertNotIn("policy", entry)
        self.assertEqual(payload["accounts"]["default"]["pools"]["agy-gemini"]["weekly_left"], 0.0)
        self.assertEqual(payload["accounts"]["pro"]["pools"]["agy-gemini"]["weekly_left"], 80.0)

        selector = _load_selector_module(_SELECTOR_DIR)
        state_path = self.home / "state.json"
        state_path.write_text(json.dumps({"agy_accounts": payload}), encoding="utf-8")
        now = NOW + timedelta(seconds=30)
        with self.assertRaises(selector.LoginUnavailable) as automatic:
            selector.select_login(
                "gemini-4-neon",
                config=config,
                state_path=state_path,
                now=now,
                profile_id="default",
                project_id="proj-1",
                session_id="sess-auto",
            )
        self.assertEqual(automatic.exception.reason, "weekly")
        self.assertEqual(automatic.exception.login_id, "default")

        authority_scope = {
            "profile_id": "default",
            "session_id": "sess-grant",
            "project_id": "proj-1",
            "grants": [
                {
                    "login_id": "pro",
                    "login_root_id": self.root_id(pro_dir),
                    "profile_id": "default",
                    "scope_kind": "project",
                    "scope_id": "proj-1",
                    "granted_at": (now - timedelta(minutes=5)).isoformat(),
                    "expires_at": (now + timedelta(minutes=30)).isoformat(),
                    "revoked_at": None,
                }
            ],
        }
        chosen = selector.select_login(
            "gemini-4-neon",
            config=config,
            state_path=state_path,
            now=now,
            profile_id="default",
            project_id="proj-1",
            session_id="sess-grant",
            authority_scope=authority_scope,
        )
        self.assertEqual(chosen.id, "pro")
        self.assertEqual(chosen.label, "Pro")
        self.assertTrue(chosen.reserve)

    def test_reserve_false_and_absent_are_ordinary(self):
        selector = _load_selector_module(_SELECTOR_DIR)
        for variant, extra in (("false", {"reserve": False}), ("absent", {})):
            work_dir = self.named_dir(f"work-{variant}")
            pro_dir = self.named_dir(f"pro-{variant}")
            clock = FakeClock(NOW)
            work_prefix = f"--gemini_dir={work_dir}"
            pro_prefix = f"--gemini_dir={pro_dir}"
            fake = FakeAgy(
                {
                    **self._fake_account_responses(
                        work_prefix, account_groups(gem_rem=0.0, gem_5h=0.9, include_3p=False)
                    ),
                    **self._fake_account_responses(
                        pro_prefix, account_groups(gem_rem=0.8, gem_5h=0.9, include_3p=False)
                    ),
                },
                clock=clock,
            )
            config = accounts_config(
                {
                    "work": {"label": "Work", "priority": 0, "gemini_dir": work_dir},
                    "pro": {"label": "Pro", "priority": 1, "gemini_dir": pro_dir, **extra},
                }
            )
            with (
                patch("hermes_platform.resolver.core.locate_command", return_value=found()),
                patch("readers.subprocess.run", side_effect=fake),
            ):
                payload = readers.read_agy_accounts(now=NOW, clock=clock, config=config)
            state_path = self.home / f"state-{variant}.json"
            state_path.write_text(json.dumps({"agy_accounts": payload}), encoding="utf-8")
            now = NOW + timedelta(seconds=30)
            chosen = selector.select_login(
                "gemini-4-neon",
                config=config,
                state_path=state_path,
                now=now,
                profile_id="default",
                project_id="proj-1",
                session_id=f"sess-{variant}",
            )
            self.assertEqual(chosen.id, "pro", variant)
            self.assertFalse(chosen.reserve, variant)

    def test_invalid_reserve_types_and_unknown_key_fail_reader_and_selector(self):
        selector = _load_selector_module(_SELECTOR_DIR)
        work_dir = self.named_dir("work-invalid")
        state_path = self.home / "state-invalid.json"

        def no_spawn(*_args, **_kwargs):
            raise AssertionError("must not spawn for invalid accounts config")

        bad_specs = [
            {"gemini_dir": work_dir, "reserve": None},
            {"gemini_dir": work_dir, "reserve": "true"},
            {"gemini_dir": work_dir, "reserve": 1},
            {"gemini_dir": work_dir, "reserve": 0},
            {"gemini_dir": work_dir, "reserve": []},
            {"gemini_dir": work_dir, "reserve": {}},
            {"gemini_dir": work_dir, "bogus": 1},
        ]
        for spec in bad_specs:
            config = accounts_config({"work": spec})
            with (
                patch("hermes_platform.resolver.core.locate_command", return_value=found()),
                patch("readers.subprocess.run", side_effect=no_spawn),
            ):
                payload = readers.read_agy_accounts(now=NOW, config=config)
            self.assertEqual(payload["schema"], 1, spec)
            self.assertEqual(payload["accounts"], {}, spec)
            with self.assertRaises(ValueError):
                readers._parse_account_specs(readers._accounts_config_raw(config)[1])
            with self.assertRaises(selector.InvalidAccountsConfigError):
                selector.select_login(
                    "gemini-4-neon", config=config, state_path=state_path, now=NOW
                )

    def test_fresh_zero_weekly_without_reset_pauses_pinned_through_selector(self):
        root = self.named_dir("work")
        clock = FakeClock(NOW)
        prefix = f"--gemini_dir={root}"
        samples = account_groups(gem_rem=0.0, gem_5h=0.5, p3_rem=0.0, p3_5h=0.5)
        for group in samples:
            for bucket in group["buckets"]:
                if bucket["window"] == "weekly":
                    bucket.pop("reset_time", None)
        fake = FakeAgy(
            {
                f"{prefix} login --status": text_proc("Signed in\n", 0),
                f"{prefix} models": text_proc(MODELS_TEXT, 0),
                f"{prefix} " + " ".join(USAGE_ARGV): completed(envelope(samples)),
            },
            clock=clock,
        )
        config = accounts_config({"work": {"label": "Work", "gemini_dir": root}})
        with (
            patch("hermes_platform.resolver.core.locate_command", return_value=found()),
            patch("readers.subprocess.run", side_effect=fake),
        ):
            payload = readers.read_agy_accounts(now=NOW, clock=clock, config=config)
        entry = payload["accounts"]["work"]
        pool = entry["pools"]["agy-gemini"]
        self.assertEqual(entry["status"], "ok")
        self.assertEqual(pool["weekly_left"], 0.0)
        self.assertIsNone(pool["weekly_reset_at"])
        self.assertIsNone(pool["pace"])
        self.assertFalse(pool["eligible"])
        self.assertEqual(pool["health"], "error")

        selector = _load_selector_module(_SELECTOR_DIR)
        state_path = self.home / "state.json"
        state_path.write_text(json.dumps({"agy_accounts": payload}), encoding="utf-8")
        now = NOW + timedelta(seconds=10)
        binding = {
            "login_id": "work",
            "login_root_id": self.root_id(root),
            "login_model": "gemini-4-neon",
        }
        with self.assertRaises(selector.LoginUnavailable) as pinned:
            selector.select_login(
                "gemini-4-neon",
                binding=binding,
                pinned=True,
                config=config,
                state_path=state_path,
                now=now,
            )
        self.assertEqual(pinned.exception.reason, "weekly")
        self.assertEqual(pinned.exception.login_id, "work")
        self.assertIsNone(pinned.exception.reset_at)
        with self.assertRaises(selector.LoginUnavailable) as unpinned:
            selector.select_login(
                "gemini-4-neon",
                config=config,
                state_path=state_path,
                now=now,
            )
        self.assertEqual(unpinned.exception.reason, "weekly")


if __name__ == "__main__":
    unittest.main()
