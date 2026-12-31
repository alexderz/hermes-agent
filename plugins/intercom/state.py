"""Intercom's read-only session view over the public storage interface.

Keep the plugin's row-shaped addressing/folding code independent of storage records; the
handle is explicitly owned by this reader and never opens a writer or migrates a store.

Uses ``persistence_assembly.open_fast_session_reader`` when the full persistence backend
is not loaded and ``open_persistence_reader`` has not been patched (tests), falling back
cleanly to ``open_persistence_reader`` for non-sqlite providers, older schemas, or any
unreadable store.
"""
from __future__ import annotations

import sys
from contextlib import ExitStack
from pathlib import Path

from hermes_constants import get_hermes_home
from persistence.conversation.sessions import CANONICAL_BOT_CHAT_TITLE, SessionOrder, SessionQuery, SessionWindow
from persistence_assembly import open_fast_session_reader, open_persistence_reader as _default_open_persistence_reader

open_persistence_reader = _default_open_persistence_reader


def _active_config():
    try:
        try:
            from . import profiles
        except ImportError:
            import profiles
        return profiles._config()
    except Exception:  # health: allow BLE001 -- unknown config falls back to canonical reader
        return None


def _try_fast_reader(home: Path):
    if open_persistence_reader is not _default_open_persistence_reader:
        return None
    if "persistence.sqlite._backend" in sys.modules:
        return None
    cfg = _active_config()
    if cfg is None:
        return None
    return open_fast_session_reader(home, config=cfg)


class SessionReader:
    CANONICAL_BOT_CHAT_TITLE = CANONICAL_BOT_CHAT_TITLE

    def __init__(self):
        self._handles = ExitStack()
        self._home = Path(get_hermes_home())
        self._fast = None
        self.store = None
        try:
            self._fast = _try_fast_reader(self._home)
            if self._fast is None:
                self._open_canonical()
        except BaseException:
            self.close()
            raise

    def _open_canonical(self):
        if self.store is None:
            self.store = self._handles.enter_context(open_persistence_reader(self._home))
            self.store.ready()
        return self.store

    def close(self):
        if self._fast is not None:
            self._fast.close()
            self._fast = None
        self._handles.close()

    def get_session(self, session_id):
        if self._fast is not None:
            return self._fast.get_session(session_id)
        row = self.store.sessions.get(session_id)
        return row.as_session_row() if row is not None else None

    def get_session_by_title(self, title):
        if self._fast is not None:
            return self._fast.get_session_by_title(title)
        row = self.store.sessions.get_by_title(title)
        return row.as_session_row() if row is not None else None

    def get_session_title(self, session_id):
        if self._fast is not None:
            return self._fast.get_session_title(session_id)
        return self.store.sessions.get_title(session_id)

    def resolve_session_id(self, session_id):
        if self._fast is not None:
            return self._fast.resolve_session_id(session_id)
        return self.store.sessions.resolve_id(session_id)

    def get_compression_tip(self, session_id):
        if self._fast is not None:
            return self._fast.get_compression_tip(session_id)
        return self.store.lineage.tip(session_id)

    def get_compression_lineage(self, session_id):
        if self._fast is not None:
            return self._fast.get_compression_lineage(session_id)
        return self.store.lineage.lineage(session_id)

    def titled_rows(self):
        if self._fast is not None:
            return self._fast.titled_rows()
        return None

    def prefix_rows(self, text: str):
        if self._fast is not None:
            return self._fast.prefix_rows(text)
        return None

    def list_sessions_rich(self, *, limit=20, offset=0, compact_rows=False,
                           order_by_last_active=False, **filters):
        store = self._open_canonical()
        query = SessionQuery(
            order=SessionOrder.LAST_ACTIVE if order_by_last_active else SessionOrder.STARTED_AT,
            **filters)
        return [row.as_list_row() for row in store.sessions.list_sessions(
            query, SessionWindow(limit=limit, offset=offset), compact_rows=compact_rows)]
