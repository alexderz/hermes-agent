"""The mutation commands that publish a new physical target or route inside the receipt write: compress commits a
prepared summary, branch an independent local route with its copied transcript and frozen policy, reset a fresh
target for a local conversation."""

import json
import sqlite3
import threading
import time
import uuid

from persistence.authority.bindings import local_session_id
from persistence.core.errors import AuthorityRefusal, SessionModelConfigUnreadable
from session_rules.route_entries import Platform, SessionEntry, SessionSource, _now, build_session_key

from .._schema import TITLE_SOURCE_DERIVED, TITLE_SOURCE_USER
from ._runtime import _json, _sqlite_payload_json
from ._runtime_guards import (active_turn_transcript_mark, has_active_branch_turn, require_branchable,
                              require_target_advanceable)
from ._runtime_picks import validate_prepared


def _profile_from_session_key(session_key):
    """Profile namespace encoded in an ``agent:<ns>:...`` gateway session key, else None: ``"default"`` for
    ``main``, ``"main"`` for the marked ``main~``, else the slot is the profile id."""
    if not session_key:
        return None
    parts = str(session_key).split(":")
    if len(parts) < 2 or parts[0] != "agent":
        return None
    namespace = parts[1] or "main"
    if namespace == "main":
        return "default"
    return "main" if namespace == "main~" else namespace


def _retired_thinking_patch(conn, target, prepared):
    """The model_config patch adding the prepared ``retired_thinking`` fingerprints to the target's stored
    rejected-thinking set, read on this receipt's connection so a concurrent 400 recovery is never lost."""
    retired = prepared.get('retired_thinking') or ()
    if not retired:
        return None
    from persistence.workers.vocabulary import ANTHROPIC_REJECTED_THINKING_MODEL_CONFIG_KEY as key
    from ..conversation._store.sessions import _parse_model_config
    row = conn.execute('SELECT model_config FROM sessions WHERE id=?', (target,)).fetchone()
    stored = _parse_model_config(row[0] if row else None).get(key)
    known = {v for v in stored if isinstance(v, str) and v} if isinstance(stored, list) else set()
    return {key: sorted(known | set(retired))}


def compress_in_transaction(holder, conn, session_id, payload, prepared, display_check=None):
    if isinstance(prepared, dict) and prepared.get('delegated'):
        return _delegated_compress_receipt(holder, conn, session_id, prepared)
    snapshot = validate_prepared(holder, conn, session_id, prepared)
    target = snapshot['target']
    from ..workers._compression import archive_on_connection
    # No worker/turn/compactor can be active: validate_prepared checks those
    # obligations on this exact connection. No separate transaction runs. Compaction is always in place.
    archive_on_connection(holder, conn, target, prepared['messages'], display_check=display_check,
                          model_config_patch=_retired_thinking_patch(conn, target, prepared))
    conn.execute('UPDATE sessions SET runtime_generation=runtime_generation+1 WHERE id=?', (session_id,))
    generation = conn.execute('SELECT runtime_generation FROM sessions WHERE id=?', (session_id,)).fetchone()[0]
    return {session_id, target}, {'target_session_id': target, 'previous_target_session_id': target,
                   'execution_generation': generation, 'message_count': len(prepared['messages']),
                   'summary': prepared.get('summary')}


def _delegated_compress_receipt(holder, conn, session_id, prepared):
    """Record a native compact without rewriting the local transcript.

    The runtime already changed its own thread. This write is the retry receipt
    only: no message rows, no generation bump, so the resident agent stays.
    Revision still advances for the logical session (the caller applies ``affected``).
    Only this request_id is popped from the pre-invocation ledger, in this same
    transaction. Other unresolved request ids stay. A crash before commit
    leaves the ledger in place.
    """
    snapshot = validate_prepared(holder, conn, session_id, prepared)
    clear_delegated_compact_pending(conn, snapshot['target'], prepared.get('request_id'))
    raw_summary = prepared.get('summary')
    summary = raw_summary if isinstance(raw_summary, dict) else {}
    target = snapshot['target']
    return {session_id}, {
        'status': 'delegated', 'summary': summary, 'compacted': True,
        'target_session_id': target, 'previous_target_session_id': target,
    }


DELEGATED_COMPACT_PENDING = '_delegated_compact_pending'
DELEGATED_COMPACT_RESERVATIONS = '_delegated_compact_reservations'
# Distinct unresolved request ids. A new id past this cap is refused; existing ids stay.
_MAX_DELEGATED_COMPACT_RESERVATIONS = 128


def _ledger_can_add(ledger, request_id) -> bool:
    """False when *request_id* is reserved, or a new id would pass the unresolved cap.

    Callers must not evict or overwrite an existing unresolved id to make room.
    """
    if request_id in ledger:
        return False
    return len(ledger) < _MAX_DELEGATED_COMPACT_RESERVATIONS


def delegated_compact_ledger(config):
    """Unresolved ``request_id -> {"status": "pending"}`` entries.

    The durable ledger is ``_delegated_compact_reservations``. A leftover
    single-slot ``_delegated_compact_pending`` value is included so an older
    reservation still fences its request_id. Entries are copied.
    """
    ledger = {}
    if not isinstance(config, dict):
        return ledger
    raw = config.get(DELEGATED_COMPACT_RESERVATIONS)
    if isinstance(raw, dict):
        for key, entry in raw.items():
            if not isinstance(key, str) or not key:
                continue
            ledger[key] = dict(entry) if isinstance(entry, dict) else {'status': 'pending'}
    legacy = config.get(DELEGATED_COMPACT_PENDING)
    legacy_id = legacy.get('request_id') if isinstance(legacy, dict) else None
    if isinstance(legacy_id, str) and legacy_id and legacy_id not in ledger:
        ledger[legacy_id] = {'status': 'pending'}
    return ledger


def drop_delegated_compact_request(config, request_id):
    """Pop one request_id from *config*. Other unresolved ids stay.

    The ledger key is removed only when it becomes empty. A legacy single-slot
    entry is removed only when it names *request_id*. Returns True when
    *config* changed.
    """
    if not isinstance(config, dict) or not isinstance(request_id, str) or not request_id:
        return False
    changed = False
    raw = config.get(DELEGATED_COMPACT_RESERVATIONS)
    if isinstance(raw, dict) and request_id in raw:
        remaining = {key: value for key, value in raw.items() if key != request_id}
        if remaining:
            config[DELEGATED_COMPACT_RESERVATIONS] = remaining
        else:
            config.pop(DELEGATED_COMPACT_RESERVATIONS, None)
        changed = True
    legacy = config.get(DELEGATED_COMPACT_PENDING)
    if isinstance(legacy, dict) and legacy.get('request_id') == request_id:
        config.pop(DELEGATED_COMPACT_PENDING, None)
        changed = True
    return changed


def clear_delegated_compact_pending(conn, session_id, request_id):
    """Pop one pre-compact reservation on this connection.

    No-op when *request_id* is missing or not reserved. An older receipt cannot
    clear another request's ledger entry, and a newer receipt cannot erase an
    older unresolved request_id.
    """
    if not session_id or not isinstance(request_id, str) or not request_id:
        return
    try:
        config = _read_session_model_config(conn, session_id)
    except SessionModelConfigUnreadable:
        return
    if not isinstance(config, dict) or not drop_delegated_compact_request(config, request_id):
        return
    _write_session_model_config(conn, session_id, config)


# In-process lock for non-SQLite fakes only. A real SQLite store never takes
# this lock: claim and confirmed-noop removal run inside one BEGIN IMMEDIATE
# transaction, so SQLite holds the write lock before model_config is read.
_DELEGATED_COMPACT_FALLBACK_LOCK = threading.RLock()


def _load_model_config(raw):
    if raw in (None, ''):
        return {}
    try:
        config = json.loads(raw)
    except (TypeError, ValueError):
        return {}
    return config if isinstance(config, dict) else {}


def _read_session_model_config(conn, session_id):
    """The session's model_config dict, or None when the row is missing or unreadable.

    Callers that need a lost-update-free read invoke this only after
    ``BEGIN IMMEDIATE`` has taken the write lock. A corrupt stored cell is
    unreadable, not an empty config: the delegated-compact ledger must not
    replace it with a tolerant read.
    """
    row = conn.execute(
        'SELECT model_config FROM sessions WHERE id=?', (session_id,),
    ).fetchone()
    if row is None:
        return None
    from persistence.conversation.sessions import is_corrupt_model_config

    if is_corrupt_model_config(row[0]):
        raise SessionModelConfigUnreadable(session_id)
    return _load_model_config(row[0])


def _write_session_model_config(conn, session_id, config):
    conn.execute(
        'UPDATE sessions SET model_config=? WHERE id=?',
        (json.dumps(config) if config else None, session_id),
    )


def _holder_execute_write(store):
    """``holder._execute_write`` when *store* is a real SQLite store, else None.

    ``_execute_write`` runs ``BEGIN IMMEDIATE`` before the callback, so the
    callback's ``SELECT model_config`` cannot race another writer. Test doubles
    that invent attributes are not SQLite stores.
    """
    for candidate in _store_candidates(store):
        holder_fn = getattr(candidate, 'holder', None)
        if not callable(holder_fn):
            continue
        holder = holder_fn()
        execute = getattr(holder, '_execute_write', None)
        conn = getattr(holder, '_conn', None)
        if callable(execute) and isinstance(conn, sqlite3.Connection):
            return execute
    return None


def _store_candidates(store):
    candidates = [store]
    sessions = getattr(store, 'sessions', None)
    if sessions is not None:
        candidates.append(sessions)
        inner = getattr(sessions, '_store', None)
        if inner is not None:
            candidates.append(inner)
    runtime = getattr(store, 'runtime', None)
    if runtime is not None:
        candidates.append(runtime)
        inner = getattr(runtime, '_store', None)
        if inner is not None:
            candidates.append(inner)
    return candidates


def _explicit_sqlite_connection(store):
    """A caller-owned connection, for a store that is not a ``SQLiteStore``."""
    candidates = [getattr(store, '_conn', None)]
    sessions = getattr(store, 'sessions', None)
    if sessions is not None:
        candidates.append(getattr(sessions, '_db', None))
        candidates.append(getattr(sessions, '_conn', None))
    for conn in candidates:
        if isinstance(conn, sqlite3.Connection):
            return conn
    return None


def _begin_immediate(conn, fn):
    """Run *fn(conn)* in one ``BEGIN IMMEDIATE`` transaction on *conn*."""
    conn.execute('BEGIN IMMEDIATE')
    try:
        result = fn(conn)
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    return result


def _sqlite_immediate(store):
    """A ``fn(conn)`` runner inside ``BEGIN IMMEDIATE``, or None for a fake store.

    Real SQLite stores always take this path. The module lock is not a
    substitute: another connection, thread, or process would still lose updates.
    """
    execute = _holder_execute_write(store)
    if execute is not None:
        return execute
    conn = _explicit_sqlite_connection(store)
    if conn is None:
        return None
    return lambda fn, _conn=conn: _begin_immediate(_conn, fn)


def _reserve_on_connection(conn, session_id, request_id):
    config = _read_session_model_config(conn, session_id)
    if config is None:
        raise LookupError(session_id)
    ledger = delegated_compact_ledger(config)
    if not _ledger_can_add(ledger, request_id):
        return False
    ledger[request_id] = {'status': 'pending'}
    config[DELEGATED_COMPACT_RESERVATIONS] = {
        key: dict(value) for key, value in ledger.items()
    }
    _write_session_model_config(conn, session_id, config)
    return True


def _clear_on_connection(conn, session_id, request_id):
    try:
        config = _read_session_model_config(conn, session_id)
    except SessionModelConfigUnreadable:
        return False
    if config is None:
        return False
    if drop_delegated_compact_request(config, request_id):
        _write_session_model_config(conn, session_id, config)
    return True


def _fallback_config(store, session_id):
    """model_config from a non-SQLite store, or None when it cannot be read."""
    sessions = getattr(store, 'sessions', None)
    if sessions is None:
        return None
    getter = getattr(sessions, 'get', None)
    if callable(getter):
        return _config_from_record(getter(session_id))
    value_getter = getattr(sessions, 'get_model_config_value', None)
    if not callable(value_getter):
        return None
    config = {}
    for key in (DELEGATED_COMPACT_RESERVATIONS, DELEGATED_COMPACT_PENDING):
        value = value_getter(session_id, key, None)
        if value is not None:
            config[key] = value
    return config


def _config_from_record(record):
    if record is None:
        return None
    if getattr(record, 'model_config_corrupt', False) is True:
        raise SessionModelConfigUnreadable('model_config_corrupt')
    if isinstance(record, dict) and record.get('model_config_corrupt') is True:
        raise SessionModelConfigUnreadable('model_config_corrupt')
    config = getattr(record, 'model_config', None) if not isinstance(record, dict) else record.get('model_config')
    if config is None and isinstance(record, dict):
        config = record.get('model_config')
    if isinstance(config, str) and config.strip():
        from persistence.conversation.sessions import is_corrupt_model_config

        if is_corrupt_model_config(config):
            raise SessionModelConfigUnreadable('model_config_corrupt')
        config = _load_model_config(config)
    if isinstance(config, dict):
        return dict(config)
    return {}


def _patch_model_config(store, session_id, patch):
    sessions = getattr(store, 'sessions', None)
    patcher = getattr(sessions, 'patch_model_config', None) if sessions is not None else None
    if not callable(patcher):
        patcher = getattr(store, 'patch_model_config', None)
    if not callable(patcher):
        raise RuntimeError('store cannot patch model_config')
    patcher(session_id, patch)


def _fallback_reserve(store, session_id, request_id):
    with _DELEGATED_COMPACT_FALLBACK_LOCK:
        config = _fallback_config(store, session_id)
        if config is None:
            raise LookupError(session_id)
        ledger = delegated_compact_ledger(config)
        if not _ledger_can_add(ledger, request_id):
            return False
        prior = set(ledger)
        ledger[request_id] = {'status': 'pending'}
        _patch_model_config(store, session_id, {
            DELEGATED_COMPACT_RESERVATIONS: {
                key: dict(value) for key, value in ledger.items()
            },
        })
        stored = delegated_compact_ledger(_fallback_config(store, session_id) or {})
        if request_id not in stored or not prior <= set(stored):
            raise RuntimeError('delegated compact reservation was not durable')
        if stored[request_id].get('status') != 'pending':
            raise RuntimeError('delegated compact reservation was not durable')
        return True


def _fallback_clear(store, session_id, request_id):
    with _DELEGATED_COMPACT_FALLBACK_LOCK:
        try:
            current = _fallback_config(store, session_id)
        except SessionModelConfigUnreadable:
            return False
        if not isinstance(current, dict):
            return False
        config = dict(current)
        raw = config.get(DELEGATED_COMPACT_RESERVATIONS)
        if isinstance(raw, dict):
            config[DELEGATED_COMPACT_RESERVATIONS] = dict(raw)
        if not drop_delegated_compact_request(config, request_id):
            return True
        _patch_model_config(store, session_id, {
            DELEGATED_COMPACT_RESERVATIONS: config.get(DELEGATED_COMPACT_RESERVATIONS),
            DELEGATED_COMPACT_PENDING: config.get(DELEGATED_COMPACT_PENDING),
        })
        return True


def reserve_delegated_compact(store, session_id, request_id):
    """Claim *request_id* against the latest ledger. True when newly reserved.

    Real SQLite stores always take one ``BEGIN IMMEDIATE`` transaction: the
    write lock is held before ``model_config`` is read, the id is added only
    when it is absent, and every other ledger entry is written back. A second
    connection, thread, or process cannot overwrite that claim. False means
    the id was already reserved, or a new id would grow the unresolved ledger
    past ``_MAX_DELEGATED_COMPACT_RESERVATIONS``. The row is not modified, and
    no existing unresolved id is evicted or overwritten.

    Non-SQLite fakes (``get`` / ``get_model_config_value`` plus
    ``patch_model_config``, no SQLite connection) take the module lock instead.
    That lock does not cover real SQLite stores.
    """
    if not session_id or not isinstance(request_id, str) or not request_id:
        return False
    writer = _sqlite_immediate(store)
    if writer is None:
        return _fallback_reserve(store, session_id, request_id)
    return writer(lambda conn: _reserve_on_connection(conn, session_id, request_id))


def clear_delegated_compact_reservation(store, session_id, request_id):
    """Drop one confirmed no-effect reservation. Other request ids stay.

    Real SQLite stores always pop *request_id* inside one ``BEGIN IMMEDIATE``
    transaction, so a reservation added by another connection between the read
    and the write is not erased. The ledger key is removed only when it becomes
    empty. Non-SQLite fakes take the module lock; real SQLite stores do not.
    """
    if not session_id or not isinstance(request_id, str) or not request_id:
        return False
    writer = _sqlite_immediate(store)
    if writer is None:
        return _fallback_clear(store, session_id, request_id)
    return writer(lambda conn: _clear_on_connection(conn, session_id, request_id))


# A turn in flight without a recorded claim mark (a bare lease: the legacy TUI/CLI path) rolls the
# branch back to the last row that completed a turn: an assistant reply no longer being written, or a
# standalone compaction summary (``role='user'``, hidden, no live merged user turn) that IS the whole
# transcript after a compression. Mid-turn flushes never qualify: hidden/held rows, the interim answers
# the stop gates stamp with the reason that made them interim, and tool-call rows.
_ROLLBACK_BOUNDARY_SQL = (
    "SELECT COALESCE(MAX(id), 0) FROM messages WHERE session_id=? AND active=1 AND ("
    "(role='assistant' AND (tool_calls IS NULL OR tool_calls IN ('', '[]')) "
    "AND COALESCE(display_kind, '') != 'hidden' "
    "AND COALESCE(finish_reason, '') NOT IN ('incomplete', 'verification_required', "
    "'background_completion_pending', 'verify_hook_continue', 'kanban_terminal_required')) "
    "OR (role='user' AND _compressed_summary=1 AND display_kind='hidden'))"
)


def _active_turn_ceiling(conn, target, watermark):
    """The highest row id a branch may copy while a turn is in flight on *target*.

    With a claim mark (``watermark``) every row the turn writes is above it, so ``MAX(id) <=
    watermark`` is the pre-turn transcript exactly. MID-TURN compression is the exception that has
    no row at or below the mark any more: it archives those rows (in place) or starts a continuation
    whose only pre-turn row is the summary it inserted above the mark. Either way the local probe is
    empty, so fall back to the last completed row — the summary included — rather than copying an
    empty turn. A genuinely fresh turn (Turn 1, no compression involved) has no such row and copies
    nothing. Without a mark (a bare lease: the legacy TUI/CLI path) the boundary is the last
    completed row."""
    if watermark is None:
        return conn.execute(_ROLLBACK_BOUNDARY_SQL, (target,)).fetchone()[0]
    row = conn.execute('SELECT COALESCE(MAX(id), 0) FROM messages WHERE session_id=? AND active=1 AND id<=?',
                       (target, watermark)).fetchone()[0]
    if row > 0:
        return row
    moved = conn.execute(
        'SELECT 1 FROM sessions child JOIN sessions parent ON parent.id=child.parent_session_id '
        "WHERE child.id=? AND parent.end_reason='compression' LIMIT 1", (target,)).fetchone()
    if moved is None:
        moved = conn.execute('SELECT 1 FROM messages WHERE session_id=? AND compacted=1 AND id<=? LIMIT 1',
                             (target, watermark)).fetchone()
    return conn.execute(_ROLLBACK_BOUNDARY_SQL, (target,)).fetchone()[0] if moved is not None else 0


def _branch_boundary(conn, target, through, *, replies=(), rollback_active_turn=False, watermark=None):
    """Whole-session branch boundary: the highest row id the branch copies, or ``0`` for an empty prefix.

    Without ``through`` the child copies the parent's active transcript; while a turn is in flight
    (``rollback_active_turn``) it stops at ``_active_turn_ceiling``, so that turn's prompt, partial
    tool calls/results and anything queued behind it stay out of the child — a mid-turn compression
    summary (the continuation's whole pre-turn transcript) included.
    ``through`` must name an active row of the physical target (after compression that is the
    continuation, whose ids the viewer was shown); rows appended later, even in this same commit
    window, have larger ids and stay out. ``replies``: the archived replies shown in place of a live
    join (``joined_replies``), which a viewer can pick too. While a turn is in flight a boundary above the
    ceiling names that turn's own rows, which are unanswered (in-flight ``tool_calls``, partial interim
    rows): refused as ``session_busy``, never copied. The tool results that directly follow an
    assistant boundary answer its calls, so they belong to it — bounded by the ceiling, so the
    attachment can never cross into the running turn."""
    if through is None:
        if not rollback_active_turn:
            return conn.execute('SELECT COALESCE(MAX(id), 0) FROM messages WHERE session_id=? AND active=1',
                                (target,)).fetchone()[0]
        return _active_turn_ceiling(conn, target, watermark)
    row = conn.execute('SELECT role FROM messages WHERE id=? AND session_id=? AND active=1',
                       (through, target)).fetchone()
    if row is None and through not in replies:
        raise AuthorityRefusal('invalid_params')
    ceiling = _active_turn_ceiling(conn, target, watermark) if rollback_active_turn else None
    if ceiling is not None and through > ceiling:
        raise AuthorityRefusal('session_busy')
    if row is not None and row['role'] == 'assistant':
        # Tool results attach only up to the ceiling: the running turn's rows are never pulled in.
        following = conn.execute(
            'SELECT id, role FROM messages WHERE session_id=? AND active=1 AND id>? '
            + ('' if ceiling is None else 'AND id<=? ') + 'ORDER BY id',
            (target, through) if ceiling is None else (target, through, ceiling))
        for later in following:
            if later['role'] != 'tool':
                break
            through = later['id']
    return through


def read_branch_boundary(holder, conn, session_id, through_message_id=None, *, target=None, replies=None):
    """Read authoritative branch boundary state on *conn* (shared by prepare and commit)."""
    from ..conversation._store.compaction_display import joined_replies
    from ..conversation._store.local import POLICY_PREFIX
    from ..conversation._store.local_lineage import validate_local_lineage
    if through_message_id is not None and not (type(through_message_id) is int and through_message_id > 0):
        raise AuthorityRefusal('invalid_params')
    if target is None:
        row = conn.execute('SELECT value FROM state_meta WHERE key=?',
                           (POLICY_PREFIX + session_id,)).fetchone()
        if row is None:
            raise AuthorityRefusal('runtime_coordination_required')
        target = validate_local_lineage(conn, json.loads(row[0]))
    session_ids = list({session_id, target})
    require_branchable(holder, conn, session_ids)
    rollback_active_turn = has_active_branch_turn(holder, conn, session_ids)
    watermark = active_turn_transcript_mark(conn, session_ids) if rollback_active_turn else None
    if replies is None:
        joins = joined_replies(conn, target)
        replies = [reply for ids in joins.values() for reply in ids]
    boundary = _branch_boundary(conn, target, through_message_id, replies=replies,
                                rollback_active_turn=rollback_active_turn, watermark=watermark)
    whole_tip = conn.execute('SELECT COALESCE(MAX(id), 0) FROM messages WHERE session_id=? AND active=1',
                             (target,)).fetchone()[0]
    return {
        'target': target,
        'through_message_id': through_message_id,
        'boundary': int(boundary),
        'whole_tip': int(whole_tip),
        'rollback_active_turn': bool(rollback_active_turn),
    }


def child_model_config(prepared, target):
    """Runtime fork patch plus the branch marker. The marker always wins."""
    fork_mc = (prepared or {}).get('child_model_config') or {}
    return {**fork_mc, '_branched_from': target}


def _safe_child_model_config(prepared, state):
    """Keep a prepared runtime fork patch only when target, tip, and idle state still match."""
    target = state['target']
    base = {'_branched_from': target}
    if not isinstance(prepared, dict) or not prepared.get('child_model_config'):
        return base
    if state['rollback_active_turn']:
        return base
    snapshot = prepared.get('snapshot')
    if isinstance(snapshot, dict) and snapshot.get('target') != target:
        return base
    guard = prepared.get('fork_boundary')
    if isinstance(guard, dict):
        if (guard.get('target') != target
                or guard.get('rollback_active_turn') is not False
                or guard.get('boundary') != state['boundary']
                or guard.get('whole_tip') != state['whole_tip']):
            return base
    elif state['through_message_id'] is not None and state['boundary'] < state['whole_tip']:
        return base
    return child_model_config(prepared, target)


def _child_policy(policy, child, prepared):
    """The parent's frozen policy, except editor MCP servers: the gateway prepared the child's own
    selection under the child's own scope (gateway/session_local_mcp.py ``prepare_branch_editor``).
    Copying the parent's would share its scope, borrowed credentials and live connections.
    A branch starts at Default (``ask``), as main's ACP ``fork_session`` did."""
    if 'edit_approval_policy' in policy:
        policy = {**policy, 'edit_approval_policy': 'ask'}
    if prepared is None or 'editor_mcp_json' not in prepared:
        if policy.get('editor_mcp_json'):
            raise AuthorityRefusal('runtime_coordination_required')
        return policy
    # Prepared against the parent's selection and the child id this commit derives; anything else moved.
    if child != prepared['child'] or policy.get('editor_mcp_json') != prepared['parent_editor_mcp_json']:
        raise AuthorityRefusal('revision_conflict')
    return {**policy, 'editor_mcp_json': prepared['editor_mcp_json'], 'toolsets': prepared['toolsets'],
            'config_secret_ref': prepared['config_secret_ref']}


def branch_in_transaction(holder, conn, session_id, payload, prepared=None):
    from ..conversation._store.local import POLICY_PREFIX
    from ..conversation._store.local_lineage import validate_local_lineage
    row = conn.execute('SELECT value FROM state_meta WHERE key=?',
                       (POLICY_PREFIX + session_id,)).fetchone()
    if row is None:
        raise AuthorityRefusal('runtime_coordination_required')
    saved = json.loads(row[0])
    target = validate_local_lineage(conn, saved)
    from ..conversation._store.compaction_display import joined_replies
    from ..conversation._store.messages import _clone_message_rows, _tail_rows_after_watermark
    # The child gets the separate replies themselves: display skips the join, and its own replay joins them again.
    joins = joined_replies(conn, target)
    replies = [reply for ids in joins.values() for reply in ids]
    boundary_state = read_branch_boundary(
        holder, conn, session_id, payload.get('through_message_id'), target=target, replies=replies)
    request_id = (prepared or {}).get('request_id') or ('branch:' + uuid.uuid4().hex)
    child = local_session_id(saved['profile_id'], saved['principal_id'], request_id)
    policy = _child_policy(saved['policy'], child, prepared)
    # The child keeps the parent's owning profile: a served secondary's origin names it
    # (``local_source``), and restore compares the stored origin against that exactly.
    source = SessionSource(Platform.LOCAL, child, user_id=saved['principal_id'], chat_type='dm',
                           profile=saved['entry']['origin'].get('profile'))
    route = build_session_key(source, profile=_profile_from_session_key(saved['route']))
    now = _now()
    entry = SessionEntry(route, child, now, now, origin=source, platform=Platform.LOCAL)
    parent = conn.execute('SELECT * FROM sessions WHERE id=?', (target,)).fetchone()
    from ..conversation._store.compression import _publish_child_session_row
    child_mc = _safe_child_model_config(prepared, boundary_state)
    from agent.delegated_runtime import (
        branch_projection_for_key,
        merge_branch_projection,
        prepared_branch_patch_is_current,
        route_assignment_key_for_policy,
        temporary_assignment_for_key,
    )
    from persistence.conversation.sessions import is_corrupt_model_config, parse_model_config
    parent_mc = parse_model_config(parent['model_config'])
    assignment_key = route_assignment_key_for_policy(
        saved['policy'], model=parent['model'], parent_model_config=parent_mc,
    )
    if assignment_key and is_corrupt_model_config(parent['model_config']):
        raise AuthorityRefusal(
            'route_assignment_unavailable', field='branch',
            detail="The parent session's runtime assignment could not be read.",
        )
    pin_mc = branch_projection_for_key(assignment_key, parent_mc) if assignment_key else {}
    temporary_assignment = (
        temporary_assignment_for_key(assignment_key, parent_mc) if assignment_key else False
    )
    if pin_mc:
        # A fresh native fork patch may keep its own ACP child thread only when its
        # verified pin/restriction identity still matches the authoritative parent row.
        # A temporary override never copies its override/native handles: any prepared
        # runtime patch is dropped for the verified projection alone.
        if temporary_assignment:
            child_mc = {k: v for k, v in child_mc.items() if k != assignment_key}
        elif not prepared_branch_patch_is_current(child_mc, pin_mc):
            child_mc = {'_branched_from': boundary_state['target']}
        child_mc = merge_branch_projection(child_mc, pin_mc)
    child_mc = {**child_mc, '_branched_from': target}
    _publish_child_session_row(holder, conn, parent, parent_session_id=target,
        child_session_id=child, source=policy['source'], model=policy['model'],
        model_config=child_mc, system_prompt=None,
        cwd=policy['cwd'], profile_name=parent['profile_name'])
    conn.execute('UPDATE sessions SET session_key=?,chat_id=?,origin_json=?,system_prompt_hash=? WHERE id=?',
                 (route, child, _json(source.to_dict()), parent['system_prompt_hash'], child))
    ids, tools = _tail_rows_after_watermark(holder, conn,
        'SELECT id,tool_calls FROM messages WHERE session_id=? AND id<=? '
        'AND (active=1 OR id IN (SELECT value FROM json_each(?))) '
        'AND id NOT IN (SELECT value FROM json_each(?)) ORDER BY id',
        [target, boundary_state['boundary'], json.dumps(replies), json.dumps(list(joins))])
    _clone_message_rows(holder, conn, ids, session_id=child)
    max_copied = conn.execute('SELECT MAX(id) FROM messages WHERE session_id=?', (child,)).fetchone()
    fork_after_row_id = int(max_copied[0]) if (max_copied and max_copied[0] is not None) else 0
    # Keeps what the child row was published with (the marker and the parent's inherited keys).
    conn.execute("UPDATE sessions SET message_count=?,tool_call_count=?,"
                 "model_config=json_set(COALESCE(model_config,'{}'),'$._fork_after_row_id',?) WHERE id=?",
                 (len(ids), tools, fork_after_row_id, child))
    from ..conversation._store.titles import _set_session_title_in_transaction
    if payload.get('title'):
        _set_session_title_in_transaction(holder, conn, child, payload['title'], source=TITLE_SOURCE_USER)
    else:
        from .._schema import next_title_in_lineage
        # Untitled branch: the next name in the parent's lineage ("my session" → "my session #2"),
        # same rule as the legacy TUI /branch, so the child is its own titled sidebar row.
        _set_session_title_in_transaction(holder, conn, child, next_title_in_lineage(conn, parent['title'] or 'branch'),
                                          source=TITLE_SOURCE_DERIVED)
    receipt = dict(profile_id=saved['profile_id'], principal_id=saved['principal_id'],
                   request_id=request_id, session_id=child, route=route, entry=entry.to_dict(), policy=policy)
    # The copied policy holds the parent's picks; the child's refresh must keep them as picks, not defaults.
    # Always written: a receipt without it predates the field, and picks_on reads that one's lineage.
    from ._runtime_picks import picks_on
    receipt['picks'] = sorted(picks_on(conn, session_id))
    conn.execute("INSERT INTO gateway_routing(scope,session_key,entry_json,updated_at) VALUES('',?,?,?)",
                 (route, _json(entry.to_dict()), now.timestamp()))
    conn.execute('INSERT INTO state_meta(key,value) VALUES(?,?)', (POLICY_PREFIX + child, _sqlite_payload_json(receipt)))
    return {session_id}, {'branched_session_id': child, 'copied_messages': len(ids)}


def reset_in_transaction(holder, conn, session_id, payload):
    from ..conversation._store.local import POLICY_PREFIX
    from ..conversation._store.local_lineage import advance_local_target, validate_local_lineage
    saved = conn.execute('SELECT value FROM state_meta WHERE key=?',
                         (POLICY_PREFIX + session_id,)).fetchone()
    if saved is None:
        raise AuthorityRefusal('runtime_coordination_required')
    receipt = json.loads(saved[0])
    target = validate_local_lineage(conn, receipt)
    from ..workers._runtime_workers import discard_orphan_workers_on_reset, runtime_lineage
    discard_orphan_workers_on_reset(conn, runtime_lineage(conn, session_id))
    require_target_advanceable(holder, conn, list({session_id, target}))
    parent = conn.execute('SELECT * FROM sessions WHERE id=?', (target,)).fetchone()
    policy = receipt['policy']
    previous = SessionEntry.from_dict(receipt['entry'])
    now = _now()
    child_id = uuid.uuid4().hex
    entry = SessionEntry(previous.session_key, child_id, now, now,
        origin=previous.origin, platform=previous.platform, chat_type=previous.chat_type,
        display_name=previous.display_name, is_fresh_reset=True)
    from ..conversation._store.compression import _publish_child_session_row
    from ..conversation._store.messages import _bump_conversation_generation
    _publish_child_session_row(holder, conn, parent, parent_session_id=target,
        child_session_id=child_id, source=policy['source'], model=policy['model'],
        model_config={'_reset_from': target}, system_prompt=None,
        cwd=policy['cwd'], profile_name=parent['profile_name'])
    conn.execute("UPDATE sessions SET ended_at=?,end_reason='session_reset' WHERE id=?", (time.time(), target))
    _bump_conversation_generation(holder, conn, target, 'session_reset')
    advance_local_target(conn, target, child_id, entry=entry.to_dict())
    conn.execute('UPDATE sessions SET runtime_generation=runtime_generation+1 WHERE id=?', (session_id,))
    generation = conn.execute('SELECT runtime_generation FROM sessions WHERE id=?', (session_id,)).fetchone()[0]
    # advance_local_target already advances the logical owner's revision.
    return set(), {'target_session_id': child_id, 'previous_target_session_id': target,
                   'execution_generation': generation}