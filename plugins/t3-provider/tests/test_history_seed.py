"""History handoff rendered into a fresh T3 thread's initial message."""

from __future__ import annotations

import sys
from pathlib import Path

_PLUGIN_DIR = str(Path(__file__).resolve().parents[1])
if _PLUGIN_DIR not in sys.path:
    sys.path.insert(0, _PLUGIN_DIR)

from history_seed import DEFAULT_HISTORY_SEED_MAX_CHARS, build_t3_initial_message


def test_fresh_session_returns_user_message_unchanged() -> None:
    secret = "token=super-secret-value"
    assert build_t3_initial_message("hello", None) == "hello"
    assert build_t3_initial_message("hello", []) == "hello"
    assert build_t3_initial_message("hello", [{"role": "user", "content": "hello"}]) == "hello"
    assert (
        build_t3_initial_message(
            "hello",
            [{"role": "system", "content": "system prompt"}, {"role": "user", "content": "hello"}],
        )
        == "hello"
    )
    assert build_t3_initial_message(secret, None) == secret
    assert build_t3_initial_message("hello\n", [{"role": "user", "content": "hello"}]) == "hello\n"


def test_trailing_user_row_stripped_only_when_it_matches() -> None:
    kept = build_t3_initial_message(
        "brand new",
        [
            {"role": "user", "content": "first"},
            {"role": "assistant", "content": "ack"},
            {"role": "user", "content": "unanswered"},
        ],
    )
    assert "[USER]\nunanswered" in kept
    assert "[CURRENT USER MESSAGE]\nbrand new" in kept

    stripped = build_t3_initial_message(
        "  current  ",
        [
            {"role": "user", "content": "earlier"},
            {"role": "assistant", "content": "reply"},
            {"role": "user", "content": "current"},
        ],
    )
    assert "[USER]\nearlier" in stripped
    assert "[USER]\ncurrent" not in stripped
    assert stripped.endswith("[CURRENT USER MESSAGE]\n  current  ")


def test_system_rows_skipped_and_roles_rendered() -> None:
    tool_text = "x" * 450
    rendered = build_t3_initial_message(
        "next",
        [
            {"role": "system", "content": "SYSTEM SECRET PROMPT"},
            "not-a-row",
            {"role": "user", "content": "hi"},
            {
                "role": "assistant",
                "content": "working",
                "tool_calls": [
                    {"type": "function", "function": {"name": "read_file"}},
                    {"type": "function", "function": {"name": "terminal"}},
                ],
            },
            {"role": "tool", "content": tool_text},
            {"role": "assistant", "content": "", "tool_calls": [{"name": "grep"}]},
            {"role": "user", "content": "next"},
        ],
        session_id="sess-9",
        cwd="/work/alpha",
        project_name="Alpha",
        project_folders=("/work/alpha", "/work/beta"),
    )
    assert "SYSTEM SECRET PROMPT" not in rendered
    assert "not-a-row" not in rendered
    assert "[USER]\nhi" in rendered
    assert "[ASSISTANT]\nworking\n[ASSISTANT called tools: read_file, terminal]" in rendered
    assert "[TOOL RESULT]\n" + ("x" * 400) + " …" in rendered
    assert "x" * 401 not in rendered
    assert "[ASSISTANT called tools: grep]" in rendered
    assert rendered.startswith(
        "Prior conversation from this Hermes session "
        "(a fresh T3 thread was started for this turn; "
        "treat these turns as already having happened and continue from them):\n"
        "Hermes session: sess-9\n"
        "Project: Alpha\n"
        "Working directory: /work/alpha\n"
        "Project folders: /work/alpha, /work/beta\n\n"
        "<prior_hermes_session_history>\n"
    )
    assert "</prior_hermes_session_history>\n\n[CURRENT USER MESSAGE]\nnext" in rendered


def test_metadata_lines_omit_empty_fields() -> None:
    rendered = build_t3_initial_message(
        "go",
        [{"role": "assistant", "content": "ready"}],
        session_id="  ",
        cwd="",
        project_name=None,
        project_folders=("", "  "),
    )
    assert "Hermes session:" not in rendered
    assert "Project:" not in rendered
    assert "Working directory:" not in rendered
    assert "Project folders:" not in rendered
    assert "[ASSISTANT]\nready" in rendered


def test_tail_truncation_keeps_newest_turns() -> None:
    older = "O" * 80
    newer = "N" * 80
    rendered = build_t3_initial_message(
        "now",
        [
            {"role": "user", "content": older},
            {"role": "assistant", "content": newer},
        ],
        max_seed_chars=50,
    )
    assert "[… earlier turns omitted …]\n\n" in rendered
    history = rendered.split("<prior_hermes_session_history>\n", 1)[1].split("\n</prior_hermes_session_history>", 1)[0]
    tail = history.split("[… earlier turns omitted …]\n\n", 1)[1]
    assert len(tail) == 50
    assert tail == "N" * 50
    assert older not in history
    assert newer not in history
    assert DEFAULT_HISTORY_SEED_MAX_CHARS == 32_000


def test_secret_redaction_and_multipart_blocks() -> None:
    secret = "ghp_THISISASECRETVALUE12"
    prior = f"token=super-secret-value and {secret}"
    rendered = build_t3_initial_message(
        f"please keep {secret}",
        [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "hello"},
                    {"type": "image", "image_url": "http://cdn.example.test/a.png"},
                    {"type": "text", "text": prior},
                ],
            },
            {"role": "assistant", "content": [{"type": "text", "text": "noted " + secret}]},
        ],
    )
    assert "[USER]\nhello\n" in rendered
    assert "cdn.example.test" not in rendered
    assert "super-secret-value" not in rendered.split("[CURRENT USER MESSAGE]", 1)[0]
    assert secret not in rendered.split("[CURRENT USER MESSAGE]", 1)[0]
    assert "<redacted>" in rendered
    assert rendered.endswith(f"[CURRENT USER MESSAGE]\nplease keep {secret}")


def test_messages_sequence_is_not_mutated() -> None:
    messages = [
        {"role": "user", "content": "earlier"},
        {"role": "assistant", "content": "answer"},
        {"role": "user", "content": "current"},
    ]
    snapshot = [dict(row) for row in messages]
    build_t3_initial_message("current", messages, session_id="sess")
    assert messages == snapshot
