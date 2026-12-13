"""Static role-to-model policy: path resolution, live reads, statuses, writes, CLI, tool and API.

Run: python3 -m unittest discover -s plugins/model-routing/tests (from the repo root).
"""
from __future__ import annotations

import asyncio
import contextlib
import importlib.util
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import policy

SAMPLE = """\
version: 1
roles:
  owner:
    provider: hermes-agy
    model: gemini-4-neon
    pool: agy-gemini
  manager:
    provider: hermes-agy
    model: gemini-4-neon
    pool: agy-gemini
  architect:
    provider: hermes-agy
    model: gemini-4-neon
    pool: agy-gemini
  reviewer:
    provider: hermes-agy
    model: gemini-4-neon
    pool: agy-gemini
  builder:
    provider: custom:cheaperinference
    model: deepseek-v4.1-flash-1017
    pool: cheaperinference
  worker:
    provider: custom:cheaperinference
    model: deepseek-v4.1-flash-1017
    pool: cheaperinference
  auxiliary:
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
manual_only:
  - provider: openai-codex
    model: gpt-6.3-astra
    note: Use only when explicitly requested.
  - provider: hermes-agy
    model: claude-opus-5-5
    note: Manual or explicit opt-in backup when Gemini pool is paused.
"""


@contextlib.contextmanager
def active_home(path):
    from hermes_constants import reset_hermes_home_override, set_hermes_home_override
    token = set_hermes_home_override(Path(path))
    try:
        yield
    finally:
        reset_hermes_home_override(token)


def load_plugin_package():
    name = "_model_routing_policy_test"
    spec = importlib.util.spec_from_file_location(
        name, ROOT / "__init__.py", submodule_search_locations=[str(ROOT)])
    if spec is None or spec.loader is None:
        raise RuntimeError("model-routing plugin could not be loaded")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def load_dashboard_api():
    name = "_model_routing_policy_api_test"
    spec = importlib.util.spec_from_file_location(name, ROOT / "dashboard" / "plugin_api.py")
    if spec is None or spec.loader is None:
        raise RuntimeError("model-routing dashboard API could not be loaded")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class PolicyPathTests(unittest.TestCase):
    def test_profile_override_wins_and_host_root_is_the_default_write(self):
        with tempfile.TemporaryDirectory() as tmp:
            host = Path(tmp) / "host"
            profile = host / "profiles" / "work"
            profile.mkdir(parents=True)
            host_file = host / "model-policy.yaml"
            profile_file = profile / "model-policy.yaml"

            self.assertEqual(policy.default_write_path(home=profile), host_file)
            self.assertEqual(policy.policy_path(home=profile), host_file)
            self.assertIsNone(policy.load_policy(home=profile))

            host_file.write_text(SAMPLE, encoding="utf-8")
            self.assertEqual(policy.policy_path(home=profile), host_file)
            self.assertEqual(policy.load_policy(home=profile)["roles"]["owner"]["model"], "gemini-4-neon")

            profile_file.write_text(SAMPLE.replace("gemini-4-neon", "gemini-4-profile"), encoding="utf-8")
            self.assertEqual(policy.policy_path(home=profile), profile_file)
            self.assertEqual(policy.load_policy(home=profile)["roles"]["owner"]["model"], "gemini-4-profile")
            self.assertEqual(policy.default_write_path(home=profile), host_file)

    def test_a_symlinked_profile_file_falls_back_to_the_host_root(self):
        with tempfile.TemporaryDirectory() as tmp:
            host = Path(tmp) / "host"
            profile = host / "profiles" / "work"
            profile.mkdir(parents=True)
            host_file = host / "model-policy.yaml"
            host_file.write_text(SAMPLE, encoding="utf-8")
            os.symlink(host_file, profile / "model-policy.yaml")
            self.assertEqual(policy.policy_path(home=profile), host_file)

    def test_a_plain_home_is_its_own_host_root(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "home"
            home.mkdir()
            self.assertEqual(policy.host_root(home=home), home)
            self.assertEqual(policy.policy_path(home=home), home / "model-policy.yaml")


class ResolveRoleTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.host = Path(self.tmp.name) / "host"
        self.host.mkdir()
        self.path = self.host / "model-policy.yaml"
        self.path.write_text(SAMPLE, encoding="utf-8")

    def resolve(self, role, text=None):
        if text is not None:
            self.path.write_text(text, encoding="utf-8")
        return policy.resolve_role(role, home=self.host)

    def test_normal_role_reads_provider_model_and_pool(self):
        r = self.resolve("owner")
        self.assertTrue(r["found"])
        self.assertEqual((r["provider"], r["model"], r["pool"]), ("hermes-agy", "gemini-4-neon", "agy-gemini"))
        self.assertFalse(r["paused"])
        self.assertEqual(r["status"], "normal")

    def test_role_names_are_trimmed_and_case_insensitive(self):
        self.assertEqual(self.resolve("  OWNER ").get("model"), "gemini-4-neon")

    def test_pause_holds_and_never_downgrades(self):
        r = self.resolve("owner", SAMPLE.replace("  agy-gemini:\n    status: normal",
                                                 "  agy-gemini:\n    status: pause"))
        self.assertTrue(r["paused"])
        self.assertIsNone(r["provider"])
        self.assertIsNone(r["model"])
        self.assertIn("paused", r["hold_reason"])

    def test_substitute_uses_the_configured_backup(self):
        r = self.resolve("owner", SAMPLE.replace("  agy-gemini:\n    status: normal",
                                                 "  agy-gemini:\n    status: substitute"))
        self.assertFalse(r["paused"])
        self.assertTrue(r["substitute_active"])
        self.assertEqual((r["provider"], r["model"]), ("hermes-agy", "claude-opus-5-5"))

    def test_substitute_without_a_backup_fails_safely(self):
        text = SAMPLE.replace(
            "  agy-gemini:\n    status: normal\n    substitute:\n      provider: hermes-agy\n      model: claude-opus-5-5",
            "  agy-gemini:\n    status: substitute")
        r = self.resolve("owner", text)
        self.assertTrue(r["paused"])
        self.assertIn("no complete substitute", r["hold_reason"])

    def test_manual_only_holds(self):
        r = self.resolve("owner", SAMPLE.replace("  agy-gemini:\n    status: normal",
                                                 "  agy-gemini:\n    status: manual_only"))
        self.assertTrue(r["paused"])
        self.assertIn("manual-only", r["hold_reason"])

    def test_unknown_role_and_absent_policy_fail_open(self):
        self.assertEqual(self.resolve("nope"), {"found": False, "role": "nope"})
        self.path.unlink()
        self.assertEqual(policy.resolve_role("owner", home=self.host), {"found": False, "role": "owner"})

    def test_pool_status_reads_live(self):
        doc = policy.load_policy(home=self.host)
        self.assertEqual(policy.pool_status(doc, "agy-3p"), "manual_only")
        self.assertEqual(policy.pool_status(doc, "unknown-pool"), "normal")


class LiveReadTests(unittest.TestCase):
    def test_every_call_rereads_disk(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            path = home / "model-policy.yaml"
            path.write_text(SAMPLE, encoding="utf-8")
            first = policy.resolve_role("builder", home=home)
            self.assertEqual(first["model"], "deepseek-v4.1-flash-1017")
            path.write_text(SAMPLE.replace("deepseek-v4.1-flash-1017", "deepseek-v5-live"), encoding="utf-8")
            second = policy.resolve_role("builder", home=home)
            self.assertEqual(second["model"], "deepseek-v5-live")
            self.assertEqual(first["model"], "deepseek-v4.1-flash-1017")

    def test_summarize_groups_roles_in_file_order(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            (home / "model-policy.yaml").write_text(SAMPLE, encoding="utf-8")
            summary = policy.summarize_policy(policy.load_policy(home=home))
        self.assertEqual(summary["role_groups"][0]["roles"][:4], ["owner", "manager", "architect", "reviewer"])
        self.assertEqual(summary["role_groups"][0]["model"], "gemini-4-neon")
        self.assertEqual(summary["role_groups"][1]["roles"], ["builder", "worker", "auxiliary"])
        self.assertEqual(summary["paused_pools"], ["agy-3p", "codex"])


class SetPoolStatusTests(unittest.TestCase):
    def test_writes_0600_atomically_and_keeps_other_keys(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "model-policy.yaml"
            path.write_text(SAMPLE, encoding="utf-8")
            result = policy.set_pool_status("codex", "pause", path=path)
            self.assertTrue(result["ok"])
            self.assertEqual(result["status"], "pause")
            self.assertEqual(oct(path.stat().st_mode & 0o777), "0o600")
            self.assertEqual(sorted(os.listdir(tmp)), ["model-policy.yaml"])
            doc = policy.load_policy(home=tmp)
            self.assertEqual(doc["pools"]["codex"]["status"], "pause")
            self.assertEqual(doc["roles"]["owner"]["model"], "gemini-4-neon")

    def test_substitute_needs_provider_and_model_or_an_existing_block(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "model-policy.yaml"
            path.write_text(SAMPLE, encoding="utf-8")
            with self.assertRaises(policy.PolicyError):
                policy.set_pool_status("agy-3p", "substitute", path=path)
            result = policy.set_pool_status("agy-3p", "substitute", provider="hermes-agy",
                                            model="claude-opus-5-5", path=path)
            self.assertEqual(result["policy"]["pools"]["agy-3p"]["substitute"]["model"], "claude-opus-5-5")
            # A second switch reuses the stored block.
            policy.set_pool_status("agy-3p", "substitute", path=path)
            doc = policy.load_policy(home=tmp)
            self.assertEqual(doc["pools"]["agy-3p"]["substitute"]["provider"], "hermes-agy")

    def test_rejects_an_unknown_status_and_half_a_substitute(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "model-policy.yaml"
            with self.assertRaises(policy.PolicyError):
                policy.set_pool_status("codex", "maybe", path=path)
            with self.assertRaises(policy.PolicyError):
                policy.set_pool_status("codex", "substitute", provider="x", path=path)

    def test_creates_a_minimal_file_when_absent(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "nested" / "model-policy.yaml"
            policy.set_pool_status("agy-gemini", "pause", path=path)
            doc = policy.load_policy(home=Path(tmp) / "nested")
            self.assertEqual(doc["pools"]["agy-gemini"]["status"], "pause")
            self.assertEqual(doc["roles"], {})


class FailOpenTests(unittest.TestCase):
    def test_absent_policy_summarizes_to_none_and_renders_empty(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertIsNone(policy.load_policy(home=tmp))
            self.assertIsNone(policy.summarize_policy(None))
            self.assertEqual(policy.render_policy_text(None), "")

    def test_malformed_policy_reports_an_error_without_raising(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "model-policy.yaml"
            path.write_text("roles: [unclosed\n", encoding="utf-8")
            doc = policy.load_policy(home=tmp)
            self.assertIn("error", doc)
            self.assertIn("malformed", doc["error"])
            summary = policy.summarize_policy(doc)
            self.assertIn("error", summary)
            self.assertIn("Warning:", policy.render_policy_text(doc))
            self.assertFalse(policy.resolve_role("owner", home=tmp)["found"])

    def test_non_mapping_policy_is_an_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "model-policy.yaml").write_text("- one\n- two\n", encoding="utf-8")
            doc = policy.load_policy(home=tmp)
            self.assertIn("not a mapping", doc["error"])


class SymlinkSafetyTests(unittest.TestCase):
    def test_host_root_symlink_is_refused_on_read(self):
        with tempfile.TemporaryDirectory() as tmp:
            host = Path(tmp)
            real = host / "real-policy.yaml"
            real.write_text(SAMPLE, encoding="utf-8")
            os.symlink(real, host / "model-policy.yaml")
            doc = policy.load_policy(home=host)
            self.assertIn("symlink", doc["error"])
            self.assertFalse(policy.resolve_role("owner", home=host)["found"])

    def test_host_root_fallback_symlink_is_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            host = Path(tmp)
            profile = host / "profiles" / "work"
            profile.mkdir(parents=True)
            real = host / "real-policy.yaml"
            real.write_text(SAMPLE, encoding="utf-8")
            os.symlink(real, host / "model-policy.yaml")
            self.assertEqual(policy.policy_path(home=profile), host / "model-policy.yaml")
            self.assertIn("symlink", policy.load_policy(home=profile)["error"])

    def test_a_directory_policy_target_is_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            host = Path(tmp)
            (host / "model-policy.yaml").mkdir()
            doc = policy.load_policy(home=host)
            self.assertIn("not a regular file", doc["error"])
            with self.assertRaises(policy.PolicyError):
                policy.set_pool_status("codex", "pause", path=host / "model-policy.yaml")

    def test_set_pool_status_refuses_a_symlink_including_a_dangling_one(self):
        with tempfile.TemporaryDirectory() as tmp:
            host = Path(tmp)
            target = host / "model-policy.yaml"
            os.symlink(host / "missing.yaml", target)
            with self.assertRaises(policy.PolicyError):
                policy.set_pool_status("codex", "pause", path=target)
            self.assertTrue(target.is_symlink())
            self.assertFalse((host / "missing.yaml").exists())

    def test_set_pool_status_refuses_a_symlink_to_a_real_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            host = Path(tmp)
            real = host / "real.yaml"
            real.write_text(SAMPLE, encoding="utf-8")
            target = host / "model-policy.yaml"
            os.symlink(real, target)
            with self.assertRaises(policy.PolicyError):
                policy.set_pool_status("codex", "pause", path=target)
            self.assertEqual(real.read_text(encoding="utf-8"), SAMPLE)


class EncodingAndScalarTests(unittest.TestCase):
    def test_corrupt_utf8_is_reported_not_raised(self):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "model-policy.yaml").write_bytes(b"version: 1\nroles: \xff\xfe\n")
            doc = policy.load_policy(home=tmp)
            self.assertIn("UTF-8", doc["error"])
            summary = policy.summarize_policy(doc)
            json.dumps(summary)
            self.assertIn("Warning:", policy.render_policy_text(doc))

    def test_yaml_date_scalars_stay_json_safe(self):
        with tempfile.TemporaryDirectory() as tmp:
            text = SAMPLE.replace("version: 1", "version: 2026-12-13", 1)
            text = text.replace("    note: Use only when explicitly requested.", "    note: 2026-12-13")
            (Path(tmp) / "model-policy.yaml").write_text(text, encoding="utf-8")
            summary = policy.summarize_policy(policy.load_policy(home=tmp))
            encoded = json.dumps(summary)
            self.assertIn("2026-12-13", encoded)
            self.assertEqual(summary["manual_only"][0]["note"], "2026-12-13")
            self.assertIsInstance(summary["version"], str)

    def test_an_untrusted_error_key_is_dropped(self):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "model-policy.yaml").write_text(SAMPLE + "\nerror: forged\n", encoding="utf-8")
            doc = policy.load_policy(home=tmp)
            self.assertNotIn("error", doc)
            self.assertNotIn("error", policy.summarize_policy(doc))

    def test_a_pools_only_policy_does_not_error_on_missing_roles(self):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "model-policy.yaml").write_text(
                "version: 1\nroles:\npools:\n  codex:\n    status: pause\n", encoding="utf-8")
            doc = policy.load_policy(home=tmp)
            self.assertNotIn("error", doc)
            self.assertEqual(doc["roles"], {})
            self.assertFalse(policy.resolve_role("owner", home=tmp)["found"])

    def test_paused_pools_includes_status_aliases(self):
        summary = policy.summarize_policy({
            "version": 1,
            "roles": {},
            "pools": {"a": {"status": "paused"}, "b": {"status": "manual"}, "c": {"status": "normal"}},
            "manual_only": [],
            "path": "x",
        })
        self.assertEqual(summary["paused_pools"], ["a", "b"])


class CliTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.host = Path(self.tmp.name)
        (self.host / "model-policy.yaml").write_text(SAMPLE, encoding="utf-8")
        self.plugin = load_plugin_package()

    def run_cli(self, argv):
        import argparse
        parser = argparse.ArgumentParser()
        self.plugin._setup_cli(parser)
        args = parser.parse_args(argv)
        out = io.StringIO()
        with active_home(self.host), contextlib.redirect_stdout(out):
            code = self.plugin._run_cli(args)
        return code, out.getvalue()

    def test_policy_json_and_text(self):
        code, text = self.run_cli(["policy"])
        self.assertEqual(code, 0)
        self.assertIn("owner / manager / architect / reviewer -> hermes-agy / gemini-4-neon", text)
        self.assertIn("agy-3p manual_only", text)
        code, raw = self.run_cli(["policy", "--json"])
        payload = json.loads(raw)
        self.assertTrue(payload["present"])
        self.assertEqual(payload["resolved_roles"]["owner"]["model"], "gemini-4-neon")
        self.assertEqual(payload["summary"]["pools"]["codex"]["status"], "manual_only")

    def test_pool_command_updates_status_and_reports(self):
        code, text = self.run_cli(["pool", "codex", "pause"])
        self.assertEqual(code, 0)
        self.assertIn("Updated codex -> pause", text)
        self.assertIn("codex pause", text)
        doc = policy.load_policy(home=self.host)
        self.assertEqual(doc["pools"]["codex"]["status"], "pause")
        code, text = self.run_cli(["pool", "agy-3p", "substitute"])
        self.assertEqual(code, 1)
        self.assertIn("--provider", text)


class ToolTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.host = Path(self.tmp.name)
        (self.host / "model-policy.yaml").write_text(SAMPLE, encoding="utf-8")
        self.plugin = load_plugin_package()

    def call(self, args):
        with active_home(self.host):
            return json.loads(self.plugin.handle_model_policy(args))

    def test_get_returns_the_whole_policy_and_resolved_roles(self):
        payload = self.call({"action": "get"})
        self.assertTrue(payload["ok"])
        self.assertTrue(payload["present"])
        self.assertEqual(payload["resolved_roles"]["owner"]["provider"], "hermes-agy")
        self.assertEqual(payload["resolved_roles"]["builder"]["model"], "deepseek-v4.1-flash-1017")
        self.assertEqual(payload["policy"]["pools"]["agy-3p"]["status"], "manual_only")

    def test_resolve_returns_one_role_and_requires_a_name(self):
        payload = self.call({"action": "resolve", "role": "owner"})
        self.assertTrue(payload["resolved"]["found"])
        self.assertFalse(payload["resolved"]["paused"])
        missing = self.call({"action": "resolve"})
        self.assertFalse(missing["ok"])
        self.assertIn("role is required", missing["error"])

    def test_resolve_sees_a_paused_pool_live(self):
        with active_home(self.host):
            policy.set_pool_status("agy-gemini", "pause")
        payload = self.call({"action": "resolve", "role": "owner"})
        self.assertTrue(payload["resolved"]["paused"])
        self.assertIn("paused", payload["resolved"]["hold_reason"])

    def test_absent_policy_is_reported_without_error(self):
        (self.host / "model-policy.yaml").unlink()
        payload = self.call({"action": "get"})
        self.assertTrue(payload["ok"])
        self.assertFalse(payload["present"])
        self.assertEqual(payload["resolved_roles"], {})


class DashboardApiTests(unittest.TestCase):
    def test_policy_endpoint_returns_live_policy_and_resolutions(self):
        with tempfile.TemporaryDirectory() as tmp:
            host = Path(tmp)
            (host / "model-policy.yaml").write_text(SAMPLE, encoding="utf-8")
            api = load_dashboard_api()
            with active_home(host):
                payload = asyncio.run(api.policy_state())
        self.assertTrue(payload["present"])
        self.assertEqual(payload["path"], str(host / "model-policy.yaml"))
        self.assertEqual(payload["resolved_roles"]["reviewer"]["model"], "gemini-4-neon")
        self.assertEqual(payload["summary"]["pools"]["agy-3p"]["status"], "manual_only")
        self.assertEqual(payload["policy"], payload["summary"])


if __name__ == "__main__":
    unittest.main()
