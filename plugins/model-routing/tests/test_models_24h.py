"""Tests for read-only 24-hour model usage summary from state.db."""
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import core


def _make_db(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE sessions (id TEXT PRIMARY KEY, started_at REAL NOT NULL)")
    conn.execute(
        """
        CREATE TABLE session_model_usage (
            session_id TEXT NOT NULL,
            model TEXT NOT NULL,
            billing_provider TEXT NOT NULL DEFAULT '',
            billing_base_url TEXT NOT NULL DEFAULT '',
            billing_mode TEXT NOT NULL DEFAULT '',
            task TEXT NOT NULL DEFAULT '',
            api_call_count INTEGER NOT NULL DEFAULT 0,
            input_tokens INTEGER NOT NULL DEFAULT 0,
            output_tokens INTEGER NOT NULL DEFAULT 0,
            cache_read_tokens INTEGER NOT NULL DEFAULT 0
        )
        """
    )
    return conn


class ModelUsage24hTests(unittest.TestCase):
    def test_aggregates_24h_sessions_and_classifies_providers(self):
        now = 1_800_000_000.0
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "state.db"
            conn = _make_db(db)
            conn.executemany(
                "INSERT INTO sessions (id, started_at) VALUES (?, ?)",
                [
                    ("recent-1", now - 3600),
                    ("recent-2", now - 7200),
                    ("old-1", now - 90000),
                ],
            )
            conn.executemany(
                """
                INSERT INTO session_model_usage
                (session_id, model, billing_provider, billing_base_url, task,
                 api_call_count, input_tokens, output_tokens, cache_read_tokens)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    # Two trailing-slash variants of Cheaper Inference merge into one row
                    ("recent-1", "deepseek-v4.1-flash-1017", "custom", "https://api.cheaperinference.com/v1", "", 100, 500_000, 50_000, 2_000_000),
                    ("recent-2", "deepseek-v4.1-flash-1017", "custom", "https://api.cheaperinference.com/v1/", "compression", 10, 100_000, 10_000, 500_000),
                    ("recent-1", "gemini-4-neon", "hermes-agy", "agy://local", "", 20, 900_000, 100_000, 5_000_000),
                    ("recent-1", "deepseek/deepseek-v4.1-flash-1017", "openrouter", "https://openrouter.ai/api/v1", "", 40, 200_000, 30_000, 1_000_000),
                    ("recent-1", "grok-4.7", "xai-oauth", "https://api.x.ai/v1", "", 15, 150_000, 20_000, 300_000),
                    ("recent-1", "gpt-6.1-sol-900k", "openai-codex", "https://chatgpt.com/backend-api/codex", "", 12, 120_000, 15_000, 200_000),
                    ("recent-1", "claude-opus-5-5", "anthropic", "", "", 5, 50_000, 5_000, 100_000),
                    ("recent-1", "local-tiny", "custom", "http://127.0.0.1:8080/v1", "", 2, 1_000, 500, 0),
                    # Older than 24h must be excluded
                    ("old-1", "grok-4.7", "xai-oauth", "https://api.x.ai/v1", "", 999, 99_000_000, 9_000_000, 0),
                ],
            )
            conn.commit()
            conn.close()

            res = core.model_usage_24h(db, now=now, limit=6)
            self.assertEqual(res["window_hours"], 24)
            self.assertEqual(res["scope"], "new_sessions")
            self.assertEqual(len(res["models"]), 6)
            self.assertEqual(res["models"][0]["model"], "gemini-4-neon")
            self.assertEqual(res["models"][0]["provider"], "agy")
            ci_row = next(r for r in res["models"] if r["provider"] == "cheaperinference")
            self.assertEqual(ci_row["api_calls"], 110)
            self.assertEqual(ci_row["input_tokens"], 600_000)
            self.assertEqual(ci_row["output_tokens"], 60_000)
            self.assertEqual(ci_row["cache_read_tokens"], 2_500_000)
            # Totals cover all 7 recent models (not truncated by limit=6), excluding old-1
            self.assertEqual(res["totals"]["models"], 7)
            self.assertEqual(res["totals"]["api_calls"], 110 + 20 + 40 + 15 + 12 + 5 + 2)

    def test_missing_or_corrupt_db_never_raises(self):
        with tempfile.TemporaryDirectory() as tmp:
            missing = Path(tmp) / "nope.db"
            res = core.model_usage_24h(missing)
            self.assertEqual(res["models"], [])
            self.assertIsNone(res["totals"])

            corrupt = Path(tmp) / "corrupt.db"
            corrupt.write_bytes(b"not a sqlite file")
            res = core.model_usage_24h(corrupt)
            self.assertEqual(res["models"], [])
            self.assertIsNone(res["totals"])

            no_table = Path(tmp) / "empty.db"
            sqlite3.connect(no_table).close()
            res = core.model_usage_24h(no_table)
            self.assertEqual(res["models"], [])
            self.assertIsNone(res["totals"])

    def test_hostile_values_and_locked_db_never_raise(self):
        now = 1_800_000_000.0
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "state.db"
            conn = _make_db(db)
            conn.execute("INSERT INTO sessions (id, started_at) VALUES ('s1', ?)", (now - 60,))
            conn.execute(
                """
                INSERT INTO session_model_usage
                (session_id, model, billing_provider, billing_base_url,
                 api_call_count, input_tokens, output_tokens, cache_read_tokens)
                VALUES ('s1', 'm1', 'openrouter', '', ?, ?, ?, ?)
                """,
                (9e999, -50, float("inf"), 10),
            )
            conn.commit()
            res = core.model_usage_24h(db, now=now)
            self.assertEqual(len(res["models"]), 1)
            self.assertEqual(res["models"][0]["api_calls"], 0)
            self.assertEqual(res["models"][0]["input_tokens"], 0)
            self.assertEqual(res["models"][0]["output_tokens"], 0)
            self.assertEqual(res["models"][0]["cache_read_tokens"], 10)

            # Locked database must return empty instead of raising OperationalError
            conn.isolation_level = None
            conn.execute("BEGIN EXCLUSIVE")
            try:
                locked = core.model_usage_24h(db, now=now)
                self.assertEqual(locked["models"], [])
                self.assertIsNone(locked["totals"])
            finally:
                conn.execute("ROLLBACK")
                conn.close()


if __name__ == "__main__":
    unittest.main()
