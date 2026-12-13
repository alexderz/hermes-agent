"""Session questions: durable per-session questions that never block the turn.

``session_question_register`` validates the clarify base through
``clarify_question_base_v1()``, writes one ``open`` row per question and returns the ids; the
running turn continues. ``session_question_resolve`` and ``session_question_withdraw`` settle a
record in place and admit no owner input. Every call emits one session event.

The store is this plugin's own (``store.py``); the native clarify waiter, ``ask_secret`` and the
clarify tool are untouched. Interactive sessions also get a short prompt section telling the
model to register questions here instead of calling ``clarify`` or listing them in chat.
Fresh-prompt forks (``fork_origin()``) skip that section. Cache-parity forks intentionally
inherit the parent's cached prompt byte-for-byte and do not re-render it.
"""

from __future__ import annotations

import json
import logging
import os
from collections.abc import Mapping
from functools import partial
from typing import Any

from hermes_cli.plugin_events import broadcast_plugin_event, emit_plugin_session_event
from tools.clarify_tool import clarify_question_base_v1

from .store import (
    SECRET_KINDS,
    SessionQuestionStore,
    StoreBusy,
    StoreConflict,
    StoreRefused,
    validate_secret_facts,
)

LOGGER = logging.getLogger(__name__)
PLUGIN_ID = "session-questions"
TOOLSET = "session_questions"
DEFAULT_SOURCE = "chat"

_SETTLE_ARGS = frozenset({"question_id", "source"})


def _broadcast_counts_changed(session_id: str) -> None:
    try:
        broadcast_plugin_event(PLUGIN_ID, "questions.open_counts_changed", {"session_id": session_id})
    except Exception:
        LOGGER.debug("session-questions open_counts_changed broadcast skipped", exc_info=True)


def _json(payload: Mapping[str, Any]) -> str:
    return json.dumps(dict(payload), ensure_ascii=False)


def _error(message: str, **extra: Any) -> str:
    return _json({"error": message, **extra})


def _register_schema(base: Mapping[str, Any]) -> dict[str, Any]:
    item_properties = {
        "question": {"type": "string", "description": "The question text, options excluded."},
        "choices": {
            "type": "array",
            "items": {"type": "string"},
            "maxItems": base["max_choices"],
            "description": "Optional options, recommended first; omit for free text.",
        },
        "multi_select": {"type": "boolean"},
        "explanation": {"type": "string", "description": "Question-level context, if any."},
        "recommendation": {
            "type": "string",
            "description": "Why the first choice or a free-text answer is suggested.",
        },
        "choice_explanations": {
            "type": "array",
            "items": {"type": "string"},
            "description": ("Optional paragraph per choice, same order; keep pros and cons inside "
                            "that paragraph."),
        },
        "secret_kind": {
            "type": "string",
            "enum": sorted(kind for kind in SECRET_KINDS if kind),
            "description": "Optional. Omit for a normal non-secret question.",
        },
        "secret_facts": {
            "type": "object",
            "description": ("Public facts only: {name} for secret_env, or the planned "
                            "{path, mode, owner, group} for secret_file. Never a value."),
        },
        "idempotency_key": {
            "type": "string",
            "description": "Reuse to replace this question while it is still open.",
        },
    }
    return {
        "description": (
            "Register one or more questions on this session. The turn continues immediately; the "
            "person answers them in the Questions pane. A registered question is not a blocker: do "
            "not wait for it, and do not call clarify. Put an explanation or a recommendation in "
            "their own fields, never inside the question text."),
        "parameters": {
            "type": "object",
            "properties": {
                "questions": {
                    "type": "array",
                    "minItems": 1,
                    "maxItems": base["max_questions"],
                    "items": {
                        "type": "object",
                        "properties": item_properties,
                        "required": ["question"],
                    },
                },
            },
            "required": ["questions"],
        },
    }


_RESOLVE_SCHEMA = {
    "description": (
        "Mark one of this session's open questions resolved, on the same record, and stamp the "
        "source. This does not start a turn or send a message. Never pass the answer itself: a "
        "question answered in chat is resolved by this call, not by prose or a secret value."),
    "parameters": {
        "type": "object",
        "properties": {
            "question_id": {"type": "string"},
            "source": {"type": "string", "description": "Where the answer came from, e.g. chat."},
        },
        "required": ["question_id"],
    },
}

_WITHDRAW_SCHEMA = {
    "description": (
        "Withdraw one of this session's open questions, on the same record, and stamp the source. "
        "It adds no owner input and no secret value."),
    "parameters": {
        "type": "object",
        "properties": {
            "question_id": {"type": "string"},
            "source": {"type": "string", "description": "Where the withdrawal came from, e.g. chat."},
        },
        "required": ["question_id"],
    },
}


def _session(session_id: Any) -> str | None:
    return session_id if isinstance(session_id, str) and session_id.strip() else None


def _clean_choices(raw: Any, limit: int, index: int) -> tuple[list[str] | None, str | None]:
    if raw is None:
        return [], None
    if not isinstance(raw, (list, tuple)) or not all(isinstance(choice, str) for choice in raw):
        return None, f"questions[{index}].choices must be a list of strings."
    choices = [choice.strip() for choice in raw if choice.strip()]
    if raw and not choices:
        return None, f"questions[{index}].choices has no non-blank label."
    if len(choices) > limit:
        return None, f"questions[{index}].choices supports at most {limit} options."
    return choices, None


def _clean_facts(raw: Any, secret_kind: str, index: int,
                 choices: list[str]) -> tuple[dict[str, str] | None, str | None]:
    try:
        facts = validate_secret_facts(secret_kind, raw, choices)
    except ValueError as exc:
        return None, f"questions[{index}]: {exc}"
    return facts, None


def _validated_items(args: Mapping[str, Any]) -> tuple[list[dict[str, Any]] | None, str | None]:
    base = clarify_question_base_v1()
    questions = args.get("questions")
    if not isinstance(questions, list) or not questions:
        return None, "questions must be a non-empty array."
    if len(questions) > base["max_questions"]:
        return None, f"questions supports at most {base['max_questions']} items."
    items: list[dict[str, Any]] = []
    for index, raw in enumerate(questions):
        if not isinstance(raw, Mapping):
            return None, f"questions[{index}] must be an object."
        text = raw.get("question")
        if not isinstance(text, str) or not text.strip():
            return None, f"questions[{index}].question must be non-empty text."
        choices, error = _clean_choices(raw.get("choices"), base["max_choices"], index)
        if error:
            return None, error
        secret_kind = raw.get("secret_kind") or ""
        if secret_kind not in SECRET_KINDS:
            return None, f"questions[{index}].secret_kind must be empty, secret_env or secret_file."
        facts, error = _clean_facts(raw.get("secret_facts"), secret_kind, index, choices)
        if error:
            return None, error
        key = raw.get("idempotency_key")
        if key is not None and (not isinstance(key, str) or not key.strip()):
            return None, f"questions[{index}].idempotency_key must be a non-empty string."
        items.append({
            "question": text.strip(),
            "choices": choices,
            "multi_select": bool(raw.get("multi_select")),
            "explanation": raw.get("explanation"),
            "recommendation": raw.get("recommendation"),
            "choice_explanations": raw.get("choice_explanations"),
            "secret_kind": secret_kind,
            "secret_facts": facts,
            "idempotency_key": key.strip() if isinstance(key, str) else None,
        })
    return items, None


def _carries_value(args: Mapping[str, Any]) -> bool:
    """Resolve and withdraw take a record id and a source; any other content is a raw value."""
    return any(name not in _SETTLE_ARGS and value not in (None, "", [], {})
               for name, value in args.items())


def _public_question(row: Mapping[str, Any]) -> dict[str, Any]:
    return {"id": row["id"], "state": row["state"], "settlement_source": row.get("settlement_source")}


def _load_open(store: SessionQuestionStore, args: Mapping[str, Any],
               session_id: str) -> tuple[dict[str, Any] | None, str | None]:
    question_id = args.get("question_id")
    if not isinstance(question_id, str) or not question_id.strip():
        return None, _error("question_id must be a non-empty string.")
    row = store.get(question_id)
    if row is None or row["session_id"] != session_id:
        return None, _error("No such question in this session.")
    return row, None


def _handle_register(args: Mapping[str, Any], session_id: Any = None, **_kwargs: Any) -> str:
    session = _session(session_id)
    if session is None:
        return _error("Registration needs the dispatcher's session_id.")
    items, error = _validated_items(args)
    if error:
        return _error(error)
    try:
        results = SessionQuestionStore().register_many(session, items)
    except (ValueError, StoreBusy, StoreConflict, StoreRefused) as exc:
        return _error(str(exc))
    emit_plugin_session_event(PLUGIN_ID, session, "questions.registered", {
        "session_id": session,
        "question_ids": [result["id"] for result in results],
        "created_ids": [result["id"] for result in results if result["created"]],
        "states": {result["id"]: result["state"] for result in results},
    })
    _broadcast_counts_changed(session)
    return _json({"ok": True, "session_id": session, "questions": results})


def _source_arg(args: Mapping[str, Any]) -> Any:
    value = args.get("source")
    return DEFAULT_SOURCE if value is None or value == "" else value


def _receipt_matches(row: Mapping[str, Any]) -> bool:
    receipt = row.get("safe_receipt") or {}
    facts = row.get("secret_facts") or {}
    field = "name" if row["secret_kind"] == "secret_env" else "path"
    return (receipt.get("kind") == row["secret_kind"] and bool(receipt.get(field))
            and receipt.get(field) == facts.get(field))


def _capture_confirmer(profile_home: str, session_id: str, question_id: str) -> dict[str, Any] | None:
    """Public facts for one open secret question of this session; the value is never an argument."""
    try:
        row = SessionQuestionStore(home=profile_home).get(question_id)
    except (StoreBusy, ValueError):
        return None
    if row is None or row["session_id"] != session_id or row["state"] != "open" or not row["secret_kind"]:
        return None
    return {"secret_kind": row["secret_kind"], "secret_facts": dict(row["secret_facts"] or {})}


def _handle_resolve(args: Mapping[str, Any], session_id: Any = None, confirm_receipt=None,
                    **_kwargs: Any) -> str:
    session = _session(session_id)
    if session is None:
        return _error("Resolve needs the dispatcher's session_id.")
    if _carries_value(args):
        return _error("Resolve does not accept a secret value; capture it through the protected entry.")
    source = _source_arg(args)
    try:
        store = SessionQuestionStore()
        row, error = _load_open(store, args, session)
    except StoreBusy as exc:
        return _error(str(exc))
    if error:
        return error
    if row["state"] == "open" and row["secret_kind"]:
        # The native door confirms a staged receipt, an exact protected capture of this question,
        # or one unconsumed native clarify save for this session and NAME/path; prose and a raw
        # value never do. A shared NAME leaves another open question untouched.
        confirmed = None
        if callable(confirm_receipt):
            confirmed = confirm_receipt(
                session_id=session, question_id=row["id"], secret_kind=row["secret_kind"],
                secret_facts=row["secret_facts"] or {}, staged_receipt=row.get("safe_receipt"))
        if not confirmed and not _receipt_matches(row):
            return _error("A secret question stays open until a protected capture stages its receipt.",
                          question_id=row["id"], state="open")
        if confirmed and not row.get("safe_receipt"):
            try:
                store.stage_receipt(row["id"], confirmed)
            except (StoreBusy, ValueError):
                pass  # the native evidence still resolves this record; nothing unsafe is written
    try:
        row, changed = store.settle_open(session, row["id"], "resolved", source)
    except (StoreBusy, ValueError) as exc:
        return _error(str(exc))
    if row is None:
        return _error("No such question in this session.")
    emit_plugin_session_event(PLUGIN_ID, session, "questions.resolved", {
        "session_id": session, "question_id": row["id"], "state": row["state"],
        "settlement_source": row.get("settlement_source"), "changed": changed,
    })
    if changed:
        _broadcast_counts_changed(session)
    return _json({"ok": True, "changed": changed, "question": _public_question(row)})


def _handle_withdraw(args: Mapping[str, Any], session_id: Any = None, **_kwargs: Any) -> str:
    session = _session(session_id)
    if session is None:
        return _error("Withdraw needs the dispatcher's session_id.")
    if _carries_value(args):
        return _error("Withdraw does not accept a secret value.")
    source = _source_arg(args)
    try:
        store = SessionQuestionStore()
        row, error = _load_open(store, args, session)
    except StoreBusy as exc:
        return _error(str(exc))
    if error:
        return error
    try:
        row, changed = store.settle_open(session, row["id"], "withdrawn", source)
    except (StoreBusy, ValueError) as exc:
        return _error(str(exc))
    if row is None:
        return _error("No such question in this session.")
    emit_plugin_session_event(PLUGIN_ID, session, "questions.withdrawn", {
        "session_id": session, "question_id": row["id"], "state": row["state"],
        "settlement_source": row.get("settlement_source"), "changed": changed,
    })
    if changed:
        _broadcast_counts_changed(session)
    return _json({"ok": True, "changed": changed, "question": _public_question(row)})


# No person is watching a Questions pane on these platforms. Interactive web
# (``api_server``), CLI, TUI, desktop, and messaging chats stay guided.
# ``tool`` is a session-source label, not an ``agent.platform`` value.
_NO_QUESTION_PLATFORMS = frozenset({
    "subagent", "cron", "webhook", "msgraph_webhook", "curator", "batch", "kanban",
})
# Headless session sources. A kanban worker is ``platform='cli'`` with ``source='kanban'``.
_HEADLESS_SOURCES = frozenset({"kanban", "cron", "webhook"})
_GUIDANCE_SECTION = "session-questions.guidance"
_GUIDANCE_MAX_CHARS = 800
_QUESTIONS_GUIDANCE = (
    "Non-blocking decision, preference, or approval: use `session_question_register`, "
    "not `clarify` or `Q1, Q2...`.\n"
    "Secrets: `secret_kind` when supported, or `secret_capture` on delegated runtimes — "
    "never a plain question or chat.\n"
    "Fields: `explanation`, `recommendation`, `choice_explanations` (recommended first); "
    "decide reversible details.\n"
    "Never blocks; settle answered/superseded ones via `session_question_resolve` "
    "or `session_question_withdraw`."
)


def _probe(ctx: Any, name: str) -> Any:
    fn = getattr(ctx, name, None) if ctx is not None else None
    if not callable(fn):
        return None
    try:
        return fn()
    except Exception:
        LOGGER.debug("session-questions probe %s failed", name, exc_info=True)
        return None


def _delegated(ctx: Any) -> bool:
    if ctx is not None and callable(getattr(ctx, "in_delegated_child", None)):
        return bool(_probe(ctx, "in_delegated_child"))
    try:
        from hermes_cli.plugin_session import in_delegated_child
        return bool(in_delegated_child())
    except Exception:
        LOGGER.debug("session-questions delegated probe failed", exc_info=True)
        return False


def _forked(ctx: Any) -> bool:
    """True for a fresh-prompt fork (``fork_origin()`` is set).

    Cache-parity forks copy ``_cached_system_prompt`` byte-for-byte and never
    re-render this section, so they keep the parent's prompt on purpose.
    """
    if ctx is not None and callable(getattr(ctx, "fork_origin", None)):
        return bool(_probe(ctx, "fork_origin"))
    try:
        from hermes_cli.plugin_session import fork_origin
        return bool(fork_origin())
    except Exception:
        LOGGER.debug("session-questions fork probe failed", exc_info=True)
        return False


def _tool_names_omit_register(info: Mapping[str, Any]) -> bool:
    """Skip when active tools are known and ``session_question_register`` is not one of them.

    ``None`` (key absent, or value ``None``) means tools are not loaded yet — do not
    skip. An empty collection is loaded and has no register tool, so skip.
    """
    if "tool_names" not in info:
        return False
    names = info.get("tool_names")
    if names is None:
        return False
    try:
        return "session_question_register" not in names
    except TypeError:
        return True


def _skip_questions_guidance(session_info: Mapping[str, Any] | None, ctx: Any = None) -> bool:
    """True when this session should not be told to register user-facing questions."""
    info = session_info if isinstance(session_info, Mapping) else {}
    platform = str(info.get("platform") or "").strip().lower()
    source = str(info.get("source") or "").strip().lower()
    if platform in _NO_QUESTION_PLATFORMS or source in _HEADLESS_SOURCES:
        return True
    if bool(os.environ.get("HERMES_KANBAN_TASK", "").strip()):
        return True
    if _tool_names_omit_register(info):
        return True
    if _delegated(ctx) or _forked(ctx):
        return True
    cron = _probe(ctx, "current_cron_execution")
    return cron is not None


def _render_guidance(session_info: Mapping[str, Any] | None = None, ctx: Any = None) -> str:
    """Prompt text for an interactive session, or ``""`` when this render should stay silent.

    Fresh-prompt forks (``fork_origin()``) return ``""``. Cache-parity forks never
    call this: they inherit the parent's cached prompt byte-for-byte.
    """
    if _skip_questions_guidance(session_info, ctx):
        return ""
    return _QUESTIONS_GUIDANCE


def register(ctx) -> None:
    """Register the three tools, the prompt section, the secret-capture doors, and the walk.

    No store is opened and no event is emitted outside a gateway process. A context without the
    gateway-only secret doors (the validation probe, a plain CLI process) keeps the staged-receipt
    fallback, and ``admission.install(ctx)`` stays silent when no gateway authority exists.
    """
    register_confirmer = getattr(ctx, "register_secret_question_confirmer", None)
    if callable(register_confirmer):
        register_confirmer(_capture_confirmer)
    confirm_receipt = getattr(ctx, "confirm_secret_question_receipt", None)
    base = clarify_question_base_v1()
    ctx.register_tool(
        name="session_question_register", toolset=TOOLSET, schema=_register_schema(base),
        handler=_handle_register, emoji="📝", deferrable=False,
        description="Register durable questions on this session without blocking the turn.")
    ctx.register_tool(
        name="session_question_resolve", toolset=TOOLSET, schema=_RESOLVE_SCHEMA,
        handler=partial(_handle_resolve, confirm_receipt=confirm_receipt), emoji="✅",
        deferrable=False,
        description="Resolve one open session question on its own record.")
    ctx.register_tool(
        name="session_question_withdraw", toolset=TOOLSET, schema=_WITHDRAW_SCHEMA,
        handler=_handle_withdraw, emoji="🗑️", deferrable=False,
        description="Withdraw one open session question on its own record.")
    def _bound_guidance(session_info, _ctx=ctx):
        return _render_guidance(session_info, _ctx)

    ctx.register_system_prompt_section(
        _GUIDANCE_SECTION, _bound_guidance, position="after_memory", max_chars=_GUIDANCE_MAX_CHARS,
    )
    # Load walk and capacity notify: a no-op outside a gateway process, so an isolation probe
    # that only imports and registers the plugin stays silent.
    from .admission import install
    install(ctx)
