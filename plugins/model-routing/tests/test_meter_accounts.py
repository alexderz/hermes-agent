"""Meter multi-login API tests: sanitized /state projection and saved-session lookup.

Offline synthetic stores and projections only; zero inference, zero live logins.
"""

from __future__ import annotations

import asyncio
import contextlib
import importlib.util
import json
import sqlite3
import sys
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from fastapi import FastAPI
from fastapi.testclient import TestClient
from hermes_constants import reset_hermes_home_override, set_hermes_home_override
from persistence.conversation.sessions import NewSession
from persistence_assembly import open_persistence, open_persistence_reader, profile_scope, store_location

NOW = datetime(2027, 1, 1, 12, 0, tzinfo=UTC)
SECRET_DIR = "/absolute/private/agy-account-root"
ROOT_HASH = "ab" * 32
NATIVE_SESSION_ID = "native-thread-handle-SECRET"


def load_dashboard_api():
    name = "_model_routing_meter_api_test"
    spec = importlib.util.spec_from_file_location(name, ROOT / "dashboard" / "plugin_api.py")
    if spec is None or spec.loader is None:
        raise RuntimeError("model-routing dashboard API could not be loaded")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def projection(now=NOW, *, observed_at=None, stale_after_s=7200):
    observed = observed_at if observed_at is not None else (now - timedelta(minutes=1)).isoformat()
    return {
        "schema": 1,
        "stale_after_s": stale_after_s,
        "accounts": {
            "work": {
                "label": "Account A",
                "priority": 0,
                "root_id": ROOT_HASH,
                "status": "ok",
                "observed_at": observed,
                "models": ["gemini-4-neon", "claude-opus-5-5", "gpt-5.4"],
                "pools": {
                    "agy-gemini": {
                        "health": "ok",
                        "eligible": True,
                        "weekly_left": 42.0,
                        "short_left": 90.0,
                        "weekly_reset_at": (now + timedelta(hours=84)).isoformat(),
                        "short_reset_at": (now + timedelta(hours=2)).isoformat(),
                        "pace": 6.5,
                    },
                    "agy-3p": {
                        "health": "hot",
                        "eligible": True,
                        "weekly_left": 15.0,
                        "short_left": 70.0,
                        "weekly_reset_at": (now + timedelta(hours=80)).isoformat(),
                        "short_reset_at": (now + timedelta(hours=3)).isoformat(),
                        "pace": -14.0,
                    },
                },
            },
            "backup": {
                "label": "Account B",
                "priority": 1,
                "root_id": "cd" * 32,
                "status": "ok",
                "observed_at": observed,
                "models": ["gemini-4-neon"],
                "pools": {
                    "agy-gemini": {
                        "health": "ok",
                        "eligible": True,
                        "weekly_left": 88.0,
                        "short_left": 95.0,
                        "weekly_reset_at": (now + timedelta(hours=90)).isoformat(),
                        "short_reset_at": (now + timedelta(hours=4)).isoformat(),
                        "pace": 22.0,
                    }
                },
            },
            "default": {
                "label": "Account Legacy",
                "priority": 2,
                "root_id": "default",
                "status": "signed_out",
                "observed_at": observed,
                "pools": {},
            },
        },
    }


def write_state(home: Path, value):
    target = home / "plugin-data" / "model-routing" / "state.json"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(value), encoding="utf-8")


class MeterHomeMixin(unittest.TestCase):
    def setUp(self):
        self._home = tempfile.TemporaryDirectory()
        self.addCleanup(self._home.cleanup)
        self.home = Path(self._home.name)
        token = set_hermes_home_override(self.home)
        self.addCleanup(reset_hermes_home_override, token)
        self.api = load_dashboard_api()

    def make_session(self, session_id: str, *, model: str | None, model_config: dict | None = None):
        db = open_persistence(profile_scope(home=self.home))
        try:
            db.sessions.create(
                NewSession(
                    session_id=session_id,
                    source="cli",
                    model=model,
                    model_config=model_config or {},
                )
            )
        finally:
            db.close()


class StateProjectionTests(MeterHomeMixin):
    def test_state_payload_sanitizes_login_accounts_and_drops_root_identities(self):
        state = {"written_at": NOW.isoformat(), "agy_accounts": projection(now=datetime.now(UTC))}
        payload = self.api._payload(self.api._core(), state)
        accounts = payload["agy_accounts"]["accounts"]

        self.assertEqual(payload["agy_accounts"]["schema"], 1)
        self.assertEqual(set(accounts), {"work", "backup", "default"})
        self.assertEqual(accounts["work"]["label"], "Account A")
        self.assertEqual(accounts["work"]["priority"], 0)
        self.assertEqual(accounts["work"]["pools"]["agy-gemini"]["weekly_left"], 42.0)
        self.assertEqual(accounts["backup"]["label"], "Account B")
        for entry in accounts.values():
            self.assertNotIn("root_id", entry)

        dumped = json.dumps(payload, sort_keys=True)
        for secret in (ROOT_HASH, "cd" * 32, SECRET_DIR):
            self.assertNotIn(secret, dumped)

    def test_state_payload_is_legacy_unchanged_without_accounts(self):
        state = {"written_at": NOW.isoformat()}
        payload = self.api._payload(self.api._core(), state)
        self.assertNotIn("agy_accounts", payload)
        self.assertEqual(
            set(payload),
            {"written_at", "cards", "openrouter", "cheaperinference", "pick", "on_demand",
             "warning", "policy", "text"},
        )

    def test_malformed_accounts_are_omitted_not_guessed(self):
        for broken in ({"schema": 1, "accounts": []}, {"schema": 1, "accounts": "nope"},
                       {"schema": 99, "accounts": {}}, "bad"):
            payload = self.api._payload(self.api._core(), {"written_at": None, "agy_accounts": broken})
            self.assertNotIn("agy_accounts", payload)

    def test_state_payload_drops_invalid_pool_numbers_and_unknown_keys(self):
        bad = projection(now=datetime.now(UTC))
        bad["accounts"]["work"]["pools"]["agy-gemini"] = {
            "health": "ok",
            "eligible": True,
            "weekly_left": float("nan"),
            "short_left": "90",
            "weekly_reset_at": 123,
            "short_reset_at": None,
            "pace": float("inf"),
            "secret": "do-not-leak",
        }
        payload = self.api._payload(self.api._core(), {"written_at": None, "agy_accounts": bad})
        pool = payload["agy_accounts"]["accounts"]["work"]["pools"]["agy-gemini"]
        self.assertIsNone(pool["weekly_left"])
        self.assertIsNone(pool["short_left"])
        self.assertIsNone(pool["weekly_reset_at"])
        self.assertIsNone(pool["pace"])
        self.assertNotIn("secret", pool)


class SessionUsageTests(MeterHomeMixin):
    def setUp(self):
        super().setUp()
        write_state(self.home, {"written_at": NOW.isoformat(), "agy_accounts": projection(now=datetime.now(UTC))})
        self.make_session(
            "s-bound",
            model="gemini-4-neon-high",
            model_config={
                "hermes_agy_acp": {
                    "session_id": NATIVE_SESSION_ID,
                    "login_id": "work",
                    "login_root_id": ROOT_HASH,
                    "login_model": "gemini-4-neon",
                }
            },
        )
        self.make_session(
            "s-3p",
            model="claude-opus-5-5",
            model_config={
                "hermes_agy_acp": {
                    "session_id": NATIVE_SESSION_ID,
                    "login_id": "backup",
                    "login_root_id": "cd" * 32,
                    "login_model": "claude-opus-5-5",
                }
            },
        )
        self.make_session(
            "s-legacy",
            model="gemini-4-neon",
            model_config={"hermes_agy_acp": {"session_id": NATIVE_SESSION_ID}},
        )
        self.make_session(
            "s-pending",
            model="claude-opus-5-5",
            model_config={"provider": "hermes-agy"},
        )
        self.make_session("s-other", model="deepseek-v4.1-flash-1214", model_config={})
        self.make_session(
            "s-missing-login",
            model="gemini-4-neon",
            model_config={"hermes_agy_acp": {"login_id": "removed-login", "login_root_id": "ef" * 32}},
        )

        app = FastAPI()
        app.include_router(self.api.router, prefix="/api/plugins/model-routing")
        self.client = TestClient(app)

    def get(self, session_id: str):
        response = self.client.get(
            "/api/plugins/model-routing/session-usage", params={"session_id": session_id}
        )
        self.assertEqual(response.status_code, 200)
        return response.json()

    def test_bound_session_returns_saved_login_pool_windows_without_private_binding(self):
        payload = self.get("s-bound")
        self.assertTrue(payload["configured"])
        self.assertEqual(payload["state"], "bound")
        self.assertTrue(payload["pending"] is False)
        login = payload["login"]
        self.assertEqual(login["id"], "work")
        self.assertEqual(login["label"], "Account A")
        self.assertEqual(login["status"], "ok")
        self.assertEqual(login["model"], "gemini-4-neon")
        self.assertEqual(login["pool_id"], "agy-gemini")
        self.assertFalse(login["stale"])
        pool = login["pool"]
        self.assertEqual(pool["weekly_left"], 42.0)
        self.assertEqual(pool["short_left"], 90.0)
        self.assertEqual(pool["health"], "ok")
        self.assertTrue(pool["eligible"])
        self.assertEqual(pool["pace"], 6.5)
        self.assertIsInstance(pool["weekly_reset_at"], str)
        self.assertIsInstance(pool["short_reset_at"], str)

        dumped = json.dumps(payload, sort_keys=True)
        for secret in (
            ROOT_HASH, "cd" * 32, NATIVE_SESSION_ID, SECRET_DIR, "s-bound", "login_root_id",
            "root_id", "gemini_dir", "hermes_agy_acp",
        ):
            self.assertNotIn(secret, dumped)

    def test_three_p_model_uses_the_other_pool(self):
        payload = self.get("s-3p")
        self.assertEqual(payload["state"], "bound")
        self.assertEqual(payload["login"]["id"], "backup")
        self.assertEqual(payload["login"]["pool_id"], "agy-3p")
        self.assertIsNone(payload["login"]["pool"])

    def test_legacy_binding_without_login_id_resolves_to_default_login(self):
        payload = self.get("s-legacy")
        self.assertEqual(payload["state"], "bound")
        self.assertEqual(payload["login"]["id"], "default")
        self.assertEqual(payload["login"]["label"], "Account Legacy")
        self.assertEqual(payload["login"]["status"], "signed_out")
        self.assertEqual(payload["login"]["pool_id"], "agy-gemini")
        self.assertIsNone(payload["login"]["pool"])

    def test_agy_session_without_saved_assignment_is_pending(self):
        payload = self.get("s-pending")
        self.assertTrue(payload["configured"])
        self.assertEqual(payload["state"], "pending")
        self.assertTrue(payload["pending"])
        self.assertIsNone(payload["login"])
        self.assertNotIn("Account A", json.dumps(payload))

    def test_non_agy_and_unknown_sessions_are_none(self):
        for session_id in ("s-other", "does-not-exist", ""):
            payload = self.get(session_id)
            self.assertTrue(payload["configured"])
            self.assertEqual(payload["state"], "none")
            self.assertIsNone(payload["login"])
            self.assertFalse(payload["pending"])

    def test_removed_login_is_reported_missing_and_never_guessed(self):
        payload = self.get("s-missing-login")
        self.assertEqual(payload["state"], "bound")
        self.assertEqual(payload["login"]["id"], "removed-login")
        self.assertEqual(payload["login"]["label"], "removed-login")
        self.assertEqual(payload["login"]["status"], "missing")
        self.assertIsNone(payload["login"]["pool_id"])
        self.assertIsNone(payload["login"]["pool"])

    def test_stale_observation_is_flagged(self):
        write_state(
            self.home,
            {
                "written_at": NOW.isoformat(),
                "agy_accounts": projection(observed_at=(datetime.now(UTC) - timedelta(hours=5)).isoformat()),
            },
        )
        payload = self.get("s-bound")
        self.assertTrue(payload["login"]["stale"])
        self.assertEqual(payload["login"]["id"], "work")

    def test_legacy_state_without_accounts_is_unconfigured(self):
        write_state(self.home, {"written_at": NOW.isoformat()})
        payload = self.get("s-bound")
        self.assertFalse(payload["configured"])
        self.assertEqual(payload["state"], "none")
        self.assertIsNone(payload["login"])

    def test_bad_session_config_does_not_raise_and_stays_unassigned(self):
        write_state(self.home, {"written_at": NOW.isoformat(), "agy_accounts": projection(now=datetime.now(UTC))})
        db = open_persistence(profile_scope(home=self.home))
        try:
            db.sessions.create(
                NewSession(
                    session_id="s-bad-binding",
                    source="cli",
                    model="gemini-4-neon",
                    model_config={"hermes_agy_acp": "not-a-dict"},
                )
            )
        finally:
            db.close()
        payload = self.get("s-bad-binding")
        self.assertEqual(payload["state"], "pending")

    def test_route_reads_the_scoped_profile_home(self):
        other = tempfile.TemporaryDirectory()
        self.addCleanup(other.cleanup)
        other_home = Path(other.name)
        write_state(other_home, {"written_at": NOW.isoformat()})
        with patch.dict("os.environ", {"HERMES_PROFILE": "ignored"}):
            token = set_hermes_home_override(other_home)
            try:
                payload = self.get("s-bound")
            finally:
                reset_hermes_home_override(token)
        self.assertFalse(payload["configured"])
        self.assertEqual(payload["state"], "none")

    def test_same_session_id_in_another_profile_never_leaks_its_assignment(self):
        other = tempfile.TemporaryDirectory()
        self.addCleanup(other.cleanup)
        other_home = Path(other.name)
        write_state(
            other_home,
            {
                "written_at": NOW.isoformat(),
                "agy_accounts": projection(now=datetime.now(UTC)),
            },
        )
        db = open_persistence(profile_scope(home=other_home))
        try:
            db.sessions.create(
                NewSession(
                    session_id="s-bound",
                    source="cli",
                    model="gemini-4-neon",
                    model_config={"hermes_agy_acp": {"login_id": "backup", "login_model": "gemini-4-neon"}},
                )
            )
            db.sessions.create(NewSession(session_id="s-other-profile-only", source="cli", model="gemini-4-neon"))
        finally:
            db.close()
        token = set_hermes_home_override(other_home)
        try:
            other_bound = self.get("s-bound")
            other_only = self.get("s-other-profile-only")
        finally:
            reset_hermes_home_override(token)
        here_missing = self.get("s-other-profile-only")
        here_bound = self.get("s-bound")
        self.assertEqual(other_bound["login"]["id"], "backup")
        self.assertEqual(other_only["state"], "pending")
        self.assertEqual(here_missing["state"], "none")
        self.assertEqual(here_bound["login"]["id"], "work")

    def test_logical_chat_id_resolves_to_the_current_tip_after_compression(self):
        db = open_persistence(profile_scope(home=self.home))
        try:
            db.sessions.create(
                NewSession(
                    session_id="s-old-segment",
                    source="cli",
                    model="gemini-4-neon",
                    model_config={
                        "hermes_agy_acp": {
                            "login_id": "backup",
                            "login_root_id": "cd" * 32,
                            "login_model": "gemini-4-neon",
                        }
                    },
                )
            )
            db.sessions.end("s-old-segment", "compression")
            db.sessions.create(
                NewSession(
                    session_id="s-new-tip",
                    source="cli",
                    parent_session_id="s-old-segment",
                    model="gemini-4-neon",
                    model_config={
                        "hermes_agy_acp": {
                            "login_id": "work",
                            "login_root_id": ROOT_HASH,
                            "login_model": "gemini-4-neon",
                        }
                    },
                )
            )
        finally:
            db.close()
        for logical_id in ("s-old-segment", "s-new-tip"):
            payload = self.get(logical_id)
            self.assertEqual(payload["state"], "bound")
            self.assertEqual(payload["login"]["id"], "work", logical_id)
            self.assertEqual(payload["login"]["pool"]["weekly_left"], 42.0)
            self.assertNotIn("s-new-tip", json.dumps(payload))
            self.assertNotIn("s-old-segment", json.dumps(payload))

    def test_remapped_directory_with_the_same_alias_hides_the_new_balance(self):
        db = open_persistence(profile_scope(home=self.home))
        try:
            db.sessions.create(
                NewSession(
                    session_id="s-remapped",
                    source="cli",
                    model="gemini-4-neon",
                    model_config={
                        "hermes_agy_acp": {
                            "login_id": "work",
                            "login_root_id": "ff" * 32,
                            "login_model": "gemini-4-neon",
                        }
                    },
                )
            )
        finally:
            db.close()
        payload = self.get("s-remapped")
        self.assertEqual(payload["state"], "bound")
        self.assertEqual(payload["login"]["id"], "work")
        self.assertEqual(payload["login"]["status"], "remapped")
        self.assertIsNone(payload["login"]["pool_id"])
        self.assertIsNone(payload["login"]["pool"])
        self.assertNotIn("42", json.dumps(payload["login"]["pool"]))

    def test_named_login_without_saved_root_identity_fails_closed(self):
        db = open_persistence(profile_scope(home=self.home))
        try:
            db.sessions.create(
                NewSession(
                    session_id="s-no-root",
                    source="cli",
                    model="gemini-4-neon",
                    model_config={"hermes_agy_acp": {"login_id": "work", "login_model": "gemini-4-neon"}},
                )
            )
        finally:
            db.close()
        payload = self.get("s-no-root")
        self.assertEqual(payload["login"]["status"], "remapped")
        self.assertIsNone(payload["login"]["pool"])

    def test_unsafe_saved_login_id_is_never_echoed(self):
        db = open_persistence(profile_scope(home=self.home))
        try:
            db.sessions.create(
                NewSession(
                    session_id="s-unsafe",
                    source="cli",
                    model="gemini-4-neon",
                    model_config={
                        "hermes_agy_acp": {
                            "login_id": "/absolute/path/with spaces",
                            "login_root_id": ROOT_HASH,
                            "login_model": "gemini-4-neon",
                        }
                    },
                )
            )
        finally:
            db.close()
        payload = self.get("s-unsafe")
        self.assertEqual(payload["state"], "bound")
        self.assertIsNone(payload["login"]["id"])
        self.assertEqual(payload["login"]["status"], "missing")
        self.assertIsNone(payload["login"]["pool"])
        self.assertNotIn("/absolute/path/with spaces", json.dumps(payload))


class ProviderAttributionTests(MeterHomeMixin):
    """Host-precedence provider attribution, future-time rejection, explicit overlap controls."""

    def setUp(self):
        super().setUp()
        self.state = {"written_at": NOW.isoformat(), "agy_accounts": projection(now=NOW)}

    def usage(self, model, model_config, *, state=None, now=NOW):
        row = SimpleNamespace(model=model, model_config=model_config)
        with patch.object(self.api, "_read_session_row", return_value=row):
            return self.api._session_usage_payload(None, state or self.state, "sess-x", now=now)

    def test_explicit_non_agy_providers_with_overlapping_models_are_never_pending(self):
        cases = [
            ("anthropic", "claude-opus-5-5"),
            ("openrouter", "claude-opus-5-5"),
            ("custom:cheaperinference", "gemini-4-neon"),
            ("openai-codex", "gpt-5.4"),
        ]
        for provider, model in cases:
            payload = self.usage(model, {"provider": provider})
            self.assertTrue(payload["configured"], provider)
            self.assertEqual(payload["state"], "none", provider)
            self.assertFalse(payload["pending"], provider)
            self.assertIsNone(payload["login"], provider)
            self.assertNotIn('"pending": true', json.dumps(payload), provider)

    def test_actual_agy_pending_with_overlapping_model_stays_pending(self):
        payload = self.usage("claude-opus-5-5", {"provider": "hermes-agy"})
        self.assertEqual(payload["state"], "pending")
        self.assertTrue(payload["pending"])
        self.assertIsNone(payload["login"])

    def test_host_precedence_gateway_runtime_over_direct_over_departing_context_route(self):
        # Nested gateway_runtime wins over a different direct provider (host row reader).
        payload = self.usage("claude-opus-5-5", {
            "gateway_runtime": {"provider": "openrouter", "model": "claude-opus-5-5"},
            "provider": "hermes-agy",
        })
        self.assertEqual(payload["state"], "none")
        self.assertFalse(payload["pending"])

        # Direct provider wins over the departing _context_route hint.
        payload = self.usage("gemini-4-neon", {
            "provider": "hermes-agy",
            "_context_route": {"provider": "anthropic", "model": "gemini-4-neon"},
        })
        self.assertEqual(payload["state"], "pending")
        self.assertTrue(payload["pending"])

        # _context_route is the last hint when gateway_runtime and direct name nothing.
        payload = self.usage("claude-opus-5-5", {
            "_context_route": {"provider": "openrouter", "model": "claude-opus-5-5"},
        })
        self.assertEqual(payload["state"], "none")
        self.assertFalse(payload["pending"])

    def test_auto_and_unset_provider_hints_fall_through(self):
        # No explicit provider at any level: an overlapping model is a pending AGY candidate.
        for mc in ({"provider": "auto"}, {"provider": ""}, {}, {"gateway_runtime": {"provider": "auto"}}):
            payload = self.usage("gemini-4-neon", mc)
            self.assertEqual(payload["state"], "pending", mc)
            self.assertTrue(payload["pending"], mc)

        # An auto/unset higher-precedence hint is skipped in favour of the next explicit one.
        payload = self.usage("claude-opus-5-5", {
            "gateway_runtime": {"provider": "auto"},
            "provider": "anthropic",
        })
        self.assertEqual(payload["state"], "none")
        self.assertFalse(payload["pending"])

        payload = self.usage("claude-opus-5-5", {
            "provider": "auto",
            "_context_route": {"provider": "anthropic"},
        })
        self.assertEqual(payload["state"], "none")
        self.assertFalse(payload["pending"])

    def test_post_switch_away_and_explicit_other_ignore_departing_hints(self):
        # Switched away from AGY: new provider current, old AGY route only in _context_route.
        payload = self.usage("claude-opus-5-5", {
            "provider": "anthropic",
            "gateway_runtime": {"provider": "anthropic", "model": "claude-opus-5-5"},
            "_context_route": {"provider": "hermes-agy", "model": "claude-opus-5-5"},
        })
        self.assertEqual(payload["state"], "none")
        self.assertFalse(payload["pending"])

        # Explicit other provider with stale AGY binding + departing AGY route hint: not bound/pending.
        payload = self.usage("claude-opus-5-5", {
            "provider": "openrouter",
            "_context_route": {"provider": "hermes-agy", "model": "claude-opus-5-5"},
            "hermes_agy_acp": {
                "login_id": "work",
                "login_root_id": ROOT_HASH,
                "login_model": "claude-opus-5-5",
            },
        })
        self.assertEqual(payload["state"], "none")
        self.assertFalse(payload["pending"])
        self.assertIsNone(payload["login"])
        self.assertNotIn("Account A", json.dumps(payload))

    def test_far_future_observation_is_stale_like_selector(self):
        binding = {
            "hermes_agy_acp": {
                "login_id": "work",
                "login_root_id": ROOT_HASH,
                "login_model": "gemini-4-neon",
            }
        }
        future_10m = {"written_at": NOW.isoformat(), "agy_accounts": projection(
            now=NOW, observed_at=(NOW + timedelta(minutes=10)).isoformat()
        )}
        payload = self.usage("gemini-4-neon", binding, state=future_10m)
        self.assertEqual(payload["state"], "bound")
        self.assertTrue(payload["login"]["stale"])

        future_301s = {"written_at": NOW.isoformat(), "agy_accounts": projection(
            now=NOW, observed_at=(NOW + timedelta(seconds=301)).isoformat()
        )}
        self.assertTrue(self.usage("gemini-4-neon", binding, state=future_301s)["login"]["stale"])

        within_skew = {"written_at": NOW.isoformat(), "agy_accounts": projection(
            now=NOW, observed_at=(NOW + timedelta(seconds=299)).isoformat()
        )}
        payload = self.usage("gemini-4-neon", binding, state=within_skew)
        self.assertFalse(payload["login"]["stale"])

        old = {"written_at": NOW.isoformat(), "agy_accounts": projection(
            now=NOW, observed_at=(NOW - timedelta(seconds=7201)).isoformat()
        )}
        self.assertTrue(self.usage("gemini-4-neon", binding, state=old)["login"]["stale"])


class GrantOverrideMeterTests(MeterHomeMixin):
    """Saved effective-login attribution with a temporary login_override in the binding."""

    def setUp(self):
        super().setUp()
        self._write_fresh_state()
        work = {"login_id": "work", "login_root_id": ROOT_HASH, "login_model": "gemini-4-neon"}
        backup_override = {"login_id": "backup", "login_root_id": "cd" * 32, "source": "grant"}
        self.make_session(
            "s-override-grant",
            model="gemini-4-neon-high",
            model_config={"hermes_agy_acp": {"session_id": NATIVE_SESSION_ID, **work, "login_override": backup_override}},
        )
        self.make_session(
            "s-override-fallback",
            model="gemini-4-neon",
            model_config={
                "hermes_agy_acp": {
                    "session_id": NATIVE_SESSION_ID,
                    **work,
                    "login_override": {"login_id": "backup", "login_root_id": "cd" * 32, "source": "fallback"},
                }
            },
        )
        self.make_session(
            "s-override-only",
            model="gemini-4-neon",
            model_config={"hermes_agy_acp": {"session_id": NATIVE_SESSION_ID, "login_override": backup_override}},
        )
        self.make_session(
            "s-override-spaces",
            model="gemini-4-neon",
            model_config={
                "hermes_agy_acp": {
                    **work,
                    "login_override": {
                        "login_id": " backup ",
                        "login_root_id": f" {'cd' * 32} ",
                        "source": " grant ",
                    },
                }
            },
        )
        self.make_session(
            "s-override-3p",
            model="claude-opus-5-5-high",
            model_config={
                "hermes_agy_acp": {
                    "login_id": "backup",
                    "login_root_id": "cd" * 32,
                    "login_model": "claude-opus-5-5",
                    "login_override": {"login_id": "work", "login_root_id": ROOT_HASH, "source": "fallback"},
                }
            },
        )
        app = FastAPI()
        app.include_router(self.api.router, prefix="/api/plugins/model-routing")
        self.client = TestClient(app)

    def _write_fresh_state(self, observed_at=None):
        write_state(
            self.home,
            {
                "written_at": NOW.isoformat(),
                "agy_accounts": projection(now=datetime.now(UTC), observed_at=observed_at),
            },
        )

    def get(self, session_id: str):
        response = self.client.get(
            "/api/plugins/model-routing/session-usage", params={"session_id": session_id}
        )
        self.assertEqual(response.status_code, 200)
        return response.json()

    def assert_no_private(self, payload):
        dumped = json.dumps(payload, sort_keys=True)
        for secret in (
            ROOT_HASH,
            "cd" * 32,
            "ff" * 32,
            NATIVE_SESSION_ID,
            "login_override",
            "login_root_id",
            "root_id",
            "session_id",
            "source",
            "grant",
            "fallback",
        ):
            self.assertNotIn(secret, dumped)

    def test_saved_override_with_ordinary_pin_selects_override_account_and_pool(self):
        for session_id in ("s-override-grant", "s-override-fallback", "s-override-spaces"):
            payload = self.get(session_id)
            self.assertTrue(payload["configured"], session_id)
            self.assertEqual(payload["state"], "bound", session_id)
            self.assertFalse(payload["pending"], session_id)
            login = payload["login"]
            self.assertEqual(login["id"], "backup", session_id)
            self.assertEqual(login["label"], "Account B", session_id)
            self.assertEqual(login["status"], "ok", session_id)
            self.assertEqual(login["model"], "gemini-4-neon", session_id)
            self.assertEqual(login["pool_id"], "agy-gemini", session_id)
            self.assertFalse(login["stale"], session_id)
            pool = login["pool"]
            self.assertEqual(pool["weekly_left"], 88.0, session_id)
            self.assertEqual(pool["short_left"], 95.0, session_id)
            self.assertEqual(pool["pace"], 22.0, session_id)
            self.assertEqual(pool["health"], "ok", session_id)
            dumped = json.dumps(payload, sort_keys=True)
            self.assertNotIn("Account A", dumped)
            self.assertNotIn("Account Legacy", dumped)
            self.assert_no_private(payload)

    def test_override_only_binding_selects_override_not_signed_out_default(self):
        payload = self.get("s-override-only")
        self.assertEqual(payload["state"], "bound")
        login = payload["login"]
        self.assertEqual(login["id"], "backup")
        self.assertEqual(login["label"], "Account B")
        self.assertEqual(login["pool_id"], "agy-gemini")
        self.assertEqual(login["pool"]["weekly_left"], 88.0)
        self.assertEqual(login["pool"]["pace"], 22.0)
        dumped = json.dumps(payload, sort_keys=True)
        self.assertNotIn("Account Legacy", dumped)
        self.assertNotIn("default", dumped)
        self.assert_no_private(payload)

    def test_override_model_suffix_uses_override_pool(self):
        payload = self.get("s-override-grant")
        self.assertEqual(payload["login"]["id"], "backup")
        self.assertEqual(payload["login"]["model"], "gemini-4-neon")
        self.assertEqual(payload["login"]["pool_id"], "agy-gemini")
        self.assertEqual(payload["login"]["pool"]["weekly_left"], 88.0)

        payload = self.get("s-override-3p")
        self.assertEqual(payload["state"], "bound")
        login = payload["login"]
        self.assertEqual(login["id"], "work")
        self.assertEqual(login["label"], "Account A")
        self.assertEqual(login["model"], "claude-opus-5-5")
        self.assertEqual(login["pool_id"], "agy-3p")
        self.assertEqual(login["pool"]["weekly_left"], 15.0)
        self.assertEqual(login["pool"]["short_left"], 70.0)
        self.assertEqual(login["pool"]["pace"], -14.0)
        self.assertNotIn("Account B", json.dumps(payload, sort_keys=True))
        self.assert_no_private(payload)

    def test_malformed_override_fails_closed_and_never_falls_back_to_ordinary_or_default(self):
        variants = [
            "backup",
            ["backup", "cd" * 32, "grant"],
            {},
            {"login_root_id": "cd" * 32, "source": "grant"},
            {"login_id": "backup", "source": "grant"},
            {"login_id": "backup", "login_root_id": "cd" * 32},
            {"login_id": "backup", "login_root_id": "cd" * 32, "source": "other"},
            {"login_id": "backup", "login_root_id": "cd" * 32, "source": "Grant"},
            {"login_id": "backup", "login_root_id": "", "source": "grant"},
            {"login_id": "", "login_root_id": "cd" * 32, "source": "grant"},
            {"login_id": "   ", "login_root_id": "cd" * 32, "source": "grant"},
            {"login_id": "../bad", "login_root_id": "cd" * 32, "source": "grant"},
            {"login_id": 123, "login_root_id": "cd" * 32, "source": "grant"},
            {"login_id": "backup", "login_root_id": 123, "source": "grant"},
        ]
        work = {"login_id": "work", "login_root_id": ROOT_HASH, "login_model": "gemini-4-neon"}
        for index, variant in enumerate(variants):
            session_id = f"s-malformed-{index}"
            self.make_session(
                session_id,
                model="gemini-4-neon",
                model_config={"hermes_agy_acp": {**work, "login_override": variant}},
            )
            payload = self.get(session_id)
            self.assertTrue(payload["configured"], variant)
            self.assertEqual(payload["state"], "none", variant)
            self.assertFalse(payload["pending"], variant)
            self.assertIsNone(payload["login"], variant)
            dumped = json.dumps(payload, sort_keys=True)
            for forbidden in ("Account A", "Account B", "Account Legacy", "default", "42", "88"):
                self.assertNotIn(forbidden, dumped, variant)
            self.assert_no_private(payload)

    def test_unknown_override_account_is_missing_without_ordinary_or_default_leak(self):
        work = {"login_id": "work", "login_root_id": ROOT_HASH, "login_model": "gemini-4-neon"}
        self.make_session(
            "s-override-missing",
            model="gemini-4-neon",
            model_config={
                "hermes_agy_acp": {
                    **work,
                    "login_override": {"login_id": "reserve", "login_root_id": "ef" * 32, "source": "grant"},
                }
            },
        )
        payload = self.get("s-override-missing")
        self.assertEqual(payload["state"], "bound")
        login = payload["login"]
        self.assertEqual(login["id"], "reserve")
        self.assertEqual(login["label"], "reserve")
        self.assertEqual(login["status"], "missing")
        self.assertIsNone(login["pool_id"])
        self.assertIsNone(login["pool"])
        dumped = json.dumps(payload, sort_keys=True)
        for forbidden in ("Account A", "Account B", "Account Legacy", "42", "88", "95", "90"):
            self.assertNotIn(forbidden, dumped)
        self.assert_no_private(payload)

    def test_remapped_override_root_hides_readings_and_never_uses_ordinary(self):
        work = {"login_id": "work", "login_root_id": ROOT_HASH, "login_model": "gemini-4-neon"}
        self.make_session(
            "s-override-remap",
            model="gemini-4-neon",
            model_config={
                "hermes_agy_acp": {
                    **work,
                    "login_override": {"login_id": "backup", "login_root_id": "ff" * 32, "source": "fallback"},
                }
            },
        )
        fixed_now = datetime(2027, 1, 1, 12, 1, 0, tzinfo=UTC)
        observed = datetime(2027, 1, 1, 12, 0, 42, 880000, tzinfo=UTC)

        class _FixedDateTime(datetime):
            @classmethod
            def now(cls, tz=None):
                return fixed_now if tz is None else fixed_now.astimezone(tz)

        write_state(
            self.home,
            {"written_at": NOW.isoformat(), "agy_accounts": projection(now=fixed_now, observed_at=observed.isoformat())},
        )
        with patch.object(self.api, "datetime", _FixedDateTime):
            payload = self.get("s-override-remap")
        self.assertEqual(payload["state"], "bound")
        login = payload["login"]
        self.assertEqual(login["id"], "backup")
        self.assertEqual(login["label"], "Account B")
        self.assertEqual(login["status"], "remapped")
        self.assertIsNone(login["pool_id"])
        self.assertIsNone(login["pool"])
        self.assertEqual(login["observed_at"], observed.isoformat())
        self.assertIn("42", login["observed_at"])
        self.assertIn("88", login["observed_at"])
        expected = {
            "id": "backup",
            "label": "Account B",
            "priority": 1,
            "status": "remapped",
            "observed_at": observed.isoformat(),
            "stale": False,
            "model": "gemini-4-neon",
            "pool_id": None,
            "pool": None,
        }
        self.assertEqual(login, expected)
        public_without_observation = {key: value for key, value in login.items() if key != "observed_at"}
        self.assertEqual(public_without_observation, {key: value for key, value in expected.items() if key != "observed_at"})
        serialized = json.dumps(public_without_observation, sort_keys=True)
        self.assertNotIn("42", serialized)
        self.assertNotIn("88", serialized)
        self.assertNotIn("Account A", json.dumps(payload, sort_keys=True))
        self.assert_no_private(payload)

    def test_stale_override_observation_stays_on_override_not_ordinary(self):
        self._write_fresh_state(observed_at=(datetime.now(UTC) - timedelta(hours=5)).isoformat())
        payload = self.get("s-override-grant")
        self.assertEqual(payload["state"], "bound")
        self.assertEqual(payload["login"]["id"], "backup")
        self.assertEqual(payload["login"]["label"], "Account B")
        self.assertTrue(payload["login"]["stale"])
        self.assertEqual(payload["login"]["pool"]["weekly_left"], 88.0)
        self.assertNotIn("Account A", json.dumps(payload, sort_keys=True))

    def test_switch_back_reports_ordinary_after_override_removed_or_nulled(self):
        work = {"login_id": "work", "login_root_id": ROOT_HASH, "login_model": "gemini-4-neon"}
        override = {"login_id": "backup", "login_root_id": "cd" * 32, "source": "grant"}
        for session_id in ("s-return", "s-null-override"):
            self.make_session(
                session_id,
                model="gemini-4-neon",
                model_config={"hermes_agy_acp": {**work, "login_override": override}},
            )
        self.assertEqual(self.get("s-return")["login"]["id"], "backup")
        self.assertEqual(self.get("s-null-override")["login"]["id"], "backup")

        db = open_persistence(profile_scope(home=self.home))
        try:
            db.sessions.patch_model_config("s-return", {"hermes_agy_acp": dict(work)})
            db.sessions.patch_model_config(
                "s-null-override", {"hermes_agy_acp": {**work, "login_override": None}}
            )
        finally:
            db.close()

        for session_id in ("s-return", "s-null-override"):
            payload = self.get(session_id)
            self.assertEqual(payload["state"], "bound", session_id)
            login = payload["login"]
            self.assertEqual(login["id"], "work", session_id)
            self.assertEqual(login["label"], "Account A", session_id)
            self.assertEqual(login["pool_id"], "agy-gemini", session_id)
            self.assertEqual(login["pool"]["weekly_left"], 42.0, session_id)
            self.assertEqual(login["pool"]["pace"], 6.5, session_id)
            self.assertNotIn("Account B", json.dumps(payload, sort_keys=True))

    def test_explicit_non_agy_suppression_still_wins_over_a_saved_override(self):
        work = {"login_id": "work", "login_root_id": ROOT_HASH, "login_model": "gemini-4-neon"}
        self.make_session(
            "s-override-non-agy",
            model="claude-opus-5-5",
            model_config={
                "provider": "anthropic",
                "hermes_agy_acp": {
                    **work,
                    "login_override": {"login_id": "backup", "login_root_id": "cd" * 32, "source": "grant"},
                },
            },
        )
        payload = self.get("s-override-non-agy")
        self.assertEqual(payload["state"], "none")
        self.assertFalse(payload["pending"])
        self.assertIsNone(payload["login"])
        dumped = json.dumps(payload, sort_keys=True)
        self.assertNotIn("Account A", dumped)
        self.assertNotIn("Account B", dumped)
        self.assert_no_private(payload)

    def test_unconfigured_state_stays_legacy_none_with_saved_override(self):
        write_state(self.home, {"written_at": NOW.isoformat()})
        payload = self.get("s-override-grant")
        self.assertFalse(payload["configured"])
        self.assertEqual(payload["state"], "none")
        self.assertIsNone(payload["login"])

    def test_route_is_read_only_for_row_state_and_state_file(self):
        state_path = self.home / "plugin-data" / "model-routing" / "state.json"
        state_before = state_path.read_text(encoding="utf-8-sig")
        db = open_persistence(profile_scope(home=self.home))
        try:
            before = dict(db.sessions.get("s-override-grant").model_config)
        finally:
            db.close()
        self.assertEqual(self.get("s-override-grant")["login"]["id"], "backup")
        self.assertEqual(self.get("s-override-grant")["login"]["id"], "backup")
        db = open_persistence(profile_scope(home=self.home))
        try:
            after = dict(db.sessions.get("s-override-grant").model_config)
        finally:
            db.close()
        self.assertEqual(before, after)
        self.assertEqual(state_before, state_path.read_text(encoding="utf-8-sig"))


def projection_with_default(now=NOW):
    value = projection(now=now)
    observed = (now - timedelta(minutes=1)).isoformat()
    value["accounts"]["default"] = {
        "label": "Account Default",
        "priority": 1,
        "root_id": "default",
        "status": "ok",
        "observed_at": observed,
        "models": ["gemini-4-neon"],
        "pools": {
            "agy-gemini": {
                "health": "ok",
                "eligible": True,
                "weekly_left": 99.0,
                "short_left": 99.0,
                "weekly_reset_at": None,
                "short_reset_at": None,
                "pace": None,
            }
        },
    }
    return value


def projection_named_only(now=NOW):
    value = projection(now=now)
    value["accounts"].pop("default", None)
    return value


class UnassignedBindingMeterTests(MeterHomeMixin):
    """R7 B2: restriction-only / unassigned bindings are pending, never default."""

    def setUp(self):
        super().setUp()
        app = FastAPI()
        app.include_router(self.api.router, prefix="/api/plugins/model-routing")
        self.client = TestClient(app)

    def use_accounts(self, *, with_default: bool):
        accounts = projection_with_default(now=datetime.now(UTC)) if with_default else projection_named_only(now=datetime.now(UTC))
        write_state(self.home, {"written_at": NOW.isoformat(), "agy_accounts": accounts})

    def get(self, session_id: str):
        response = self.client.get(
            "/api/plugins/model-routing/session-usage", params={"session_id": session_id}
        )
        self.assertEqual(response.status_code, 200)
        return response.json()

    def make_binding_session(self, session_id: str, binding: dict, *, provider: str | None = None):
        config: dict = {"hermes_agy_acp": binding}
        if provider is not None:
            config["provider"] = provider
        self.make_session(session_id, model="gemini-4-neon", model_config=config)

    def corrupt_session_model_config(self, session_id: str):
        path = store_location(profile_scope(home=self.home))
        self.assertIsNotNone(path)
        with contextlib.closing(sqlite3.connect(path)) as connection:
            with connection:
                connection.execute(
                    "UPDATE sessions SET model_config = ? WHERE id = ?",
                    ("{not valid json", session_id),
                )

    def assert_pending_clean(self, payload: dict):
        self.assertTrue(payload["configured"])
        self.assertEqual(payload["state"], "pending")
        self.assertTrue(payload["pending"])
        self.assertIsNone(payload["login"])
        dumped = json.dumps(payload, sort_keys=True)
        for forbidden in (
            "Account Default", "Account A", "Account B", "Account Legacy",
            "default", "99", "42", "88", "90", "95",
            ROOT_HASH, "cd" * 32, NATIVE_SESSION_ID,
            "login_history_crossed", "login_root_id", "root_id", "session_id",
            "source", "grant", "fallback",
        ):
            self.assertNotIn(forbidden, dumped)

    def assert_none_clean(self, payload: dict):
        self.assertTrue(payload["configured"])
        self.assertEqual(payload["state"], "none")
        self.assertFalse(payload["pending"])
        self.assertIsNone(payload["login"])
        dumped = json.dumps(payload, sort_keys=True)
        for forbidden in (
            "Account Default", "Account A", "Account B", "Account Legacy",
            "default", "99", "42", "88",
            ROOT_HASH, "cd" * 32, NATIVE_SESSION_ID,
            "login_history_crossed", "login_root_id", "root_id", "session_id",
        ):
            self.assertNotIn(forbidden, dumped)

    def test_restriction_only_binding_is_pending_with_and_without_default_account(self):
        for with_default in (True, False):
            self.use_accounts(with_default=with_default)
            sid = f"s-restriction-only-{with_default}"
            self.make_binding_session(sid, {"login_history_crossed": True})
            self.assert_pending_clean(self.get(sid))

    def test_no_actual_assignment_binding_is_pending_with_and_without_default_account(self):
        variants = (
            {},
            {"login_model": "gemini-4-neon"},
            {"login_history_crossed": False},
            {"login_id": "   ", "session_id": "  "},
            {"login_override": None},
        )
        for with_default in (True, False):
            self.use_accounts(with_default=with_default)
            for index, binding in enumerate(variants):
                sid = f"s-unassigned-{with_default}-{index}"
                self.make_binding_session(sid, binding)
                self.assert_pending_clean(self.get(sid))

    def test_genuine_legacy_native_handle_without_login_id_still_resolves_default(self):
        handles = (
            {"session_id": "native-thread-handle-1"},
            {"acp_session_id": "acp-thread-handle-2"},
            {"session_id": "native-thread-handle-3", "login_history_crossed": True},
        )
        for with_default in (True, False):
            self.use_accounts(with_default=with_default)
            for index, binding in enumerate(handles):
                sid = f"s-legacy-native-{with_default}-{index}"
                self.make_binding_session(sid, binding)
                payload = self.get(sid)
                self.assertEqual(payload["state"], "bound")
                self.assertFalse(payload["pending"])
                login = payload["login"]
                self.assertEqual(login["id"], "default")
                if with_default:
                    self.assertEqual(login["label"], "Account Default")
                    self.assertEqual(login["status"], "ok")
                    self.assertEqual(login["pool_id"], "agy-gemini")
                    self.assertEqual(login["pool"]["weekly_left"], 99.0)
                    self.assertEqual(login["pool"]["short_left"], 99.0)
                else:
                    self.assertEqual(login["label"], "default")
                    self.assertEqual(login["status"], "missing")
                    self.assertIsNone(login["pool_id"])
                    self.assertIsNone(login["pool"])

    def test_partial_root_only_identity_fails_closed_not_default(self):
        variants = (
            {"login_root_id": ROOT_HASH},
            {"login_root_id": "cd" * 32, "login_model": "gemini-4-neon"},
            {"login_root_id": ROOT_HASH, "login_id": ""},
            {"login_root_id": ROOT_HASH, "login_id": "   "},
            {"login_root_id": ROOT_HASH, "session_id": "native-thread-handle"},
            {"login_root_id": ROOT_HASH, "login_history_crossed": True},
        )
        for with_default in (True, False):
            self.use_accounts(with_default=with_default)
            for index, binding in enumerate(variants):
                sid = f"s-root-only-{with_default}-{index}"
                self.make_binding_session(sid, binding)
                self.assert_none_clean(self.get(sid))

    def test_ordinary_pin_override_precedence_and_provider_suppression_preserved(self):
        self.use_accounts(with_default=True)
        self.make_binding_session(
            "s-ordinary-pin",
            {"login_id": "work", "login_root_id": ROOT_HASH, "login_model": "gemini-4-neon"},
        )
        ordinary = self.get("s-ordinary-pin")
        self.assertEqual(ordinary["state"], "bound")
        self.assertEqual(ordinary["login"]["id"], "work")
        self.assertEqual(ordinary["login"]["pool"]["weekly_left"], 42.0)

        self.make_binding_session(
            "s-override-wins",
            {
                "login_id": "work",
                "login_root_id": ROOT_HASH,
                "login_model": "gemini-4-neon",
                "login_override": {"login_id": "backup", "login_root_id": "cd" * 32, "source": "grant"},
            },
        )
        override = self.get("s-override-wins")
        self.assertEqual(override["state"], "bound")
        self.assertEqual(override["login"]["id"], "backup")
        self.assertEqual(override["login"]["label"], "Account B")
        self.assertEqual(override["login"]["pool"]["weekly_left"], 88.0)

        self.make_binding_session("s-restriction-other-provider", {"login_history_crossed": True}, provider="anthropic")
        self.assert_none_clean(self.get("s-restriction-other-provider"))

    def test_corrupt_outer_model_config_with_overlapping_model_fails_closed_none(self):
        bindings = (
            {"login_id": "work", "login_root_id": ROOT_HASH, "login_model": "gemini-4-neon"},
            {"login_history_crossed": True},
        )
        for with_default in (True, False):
            self.use_accounts(with_default=with_default)
            for index, binding in enumerate(bindings):
                sid = f"s-corrupt-outer-{with_default}-{index}"
                self.make_binding_session(sid, binding)
                self.corrupt_session_model_config(sid)
                with open_persistence_reader(self.home) as reader:
                    row = reader.sessions.get(sid)
                self.assertIsNotNone(row)
                self.assertTrue(row.model_config_corrupt)
                self.assertEqual(row.model, "gemini-4-neon")
                self.assertEqual(dict(row.model_config), {})
                self.assert_none_clean(self.get(sid))

    def test_corrupt_guard_preserves_valid_empty_pending_restriction_legacy_override_provider(self):
        self.use_accounts(with_default=True)
        self.make_session("s-valid-empty", model="gemini-4-neon", model_config={})
        self.assert_pending_clean(self.get("s-valid-empty"))

        self.make_binding_session("s-valid-restriction", {"login_history_crossed": True})
        self.assert_pending_clean(self.get("s-valid-restriction"))

        self.make_binding_session("s-valid-legacy", {"session_id": "native-thread-handle"})
        legacy = self.get("s-valid-legacy")
        self.assertEqual(legacy["state"], "bound")
        self.assertEqual(legacy["login"]["id"], "default")
        self.assertEqual(legacy["login"]["label"], "Account Default")
        self.assertEqual(legacy["login"]["pool"]["weekly_left"], 99.0)

        self.make_binding_session(
            "s-valid-ordinary",
            {"login_id": "work", "login_root_id": ROOT_HASH, "login_model": "gemini-4-neon"},
        )
        ordinary = self.get("s-valid-ordinary")
        self.assertEqual(ordinary["state"], "bound")
        self.assertEqual(ordinary["login"]["id"], "work")
        self.assertEqual(ordinary["login"]["pool"]["weekly_left"], 42.0)

        self.make_binding_session(
            "s-valid-override",
            {
                "login_id": "work",
                "login_root_id": ROOT_HASH,
                "login_model": "gemini-4-neon",
                "login_override": {"login_id": "backup", "login_root_id": "cd" * 32, "source": "grant"},
            },
        )
        override = self.get("s-valid-override")
        self.assertEqual(override["state"], "bound")
        self.assertEqual(override["login"]["id"], "backup")
        self.assertEqual(override["login"]["pool"]["weekly_left"], 88.0)

        self.make_binding_session("s-valid-provider", {"login_history_crossed": True}, provider="anthropic")
        self.assert_none_clean(self.get("s-valid-provider"))

    def test_branch_restriction_projection_to_sqlite_api_boundary_is_pending(self):
        from agent.delegated_runtime import branch_projection_for_key

        parent = {
            "api_mode": "r4_fake_delegated",
            "hermes_agy_acp": {
                "login_override": {"login_id": "reserve", "login_root_id": "cd" * 32, "source": "grant"}
            },
        }
        projection_one = branch_projection_for_key("hermes_agy_acp", parent)
        self.assertEqual(projection_one, {"hermes_agy_acp": {"login_history_crossed": True}})
        self.use_accounts(with_default=True)
        self.make_session("s-branch-one", model="gemini-4-neon", model_config=projection_one)
        self.assert_pending_clean(self.get("s-branch-one"))

        projection_two = branch_projection_for_key(
            "hermes_agy_acp", {"api_mode": "r4_fake_delegated", **projection_one}
        )
        self.assertEqual(projection_two, {"hermes_agy_acp": {"login_history_crossed": True}})
        self.make_session("s-branch-two", model="gemini-4-neon", model_config=projection_two)
        self.assert_pending_clean(self.get("s-branch-two"))


class DirectRouteSerializationTests(MeterHomeMixin):
    def test_async_route_returns_json_serializable_payload(self):
        write_state(self.home, {"written_at": NOW.isoformat(), "agy_accounts": projection(now=datetime.now(UTC))})
        self.make_session(
            "s-direct",
            model="gemini-4-neon",
            model_config={"hermes_agy_acp": {"login_id": "work", "login_model": "gemini-4-neon"}},
        )
        result = asyncio.run(self.api.session_usage(session_id="s-direct"))
        dumped = json.dumps(result)
        self.assertIn("Account A", dumped)
        self.assertEqual(result["state"], "bound")


if __name__ == "__main__":
    unittest.main()
