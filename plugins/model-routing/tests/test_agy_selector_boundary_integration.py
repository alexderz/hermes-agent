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
