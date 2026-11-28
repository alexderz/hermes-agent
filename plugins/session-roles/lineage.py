"""Compression-lineage lookups and off-loop persistence access."""

from __future__ import annotations

import asyncio
import contextvars
import logging
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Callable, TypeVar

from hermes_constants import get_hermes_home

logger = logging.getLogger(__name__)

T = TypeVar("T")


def _run_off_loop(fn: Callable[..., T], *args: Any, **kwargs: Any) -> T:
    """Run ``fn`` off a live asyncio loop. Nested calls see no loop and run inline."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return fn(*args, **kwargs)
    ctx = contextvars.copy_context()
    with ThreadPoolExecutor(
        max_workers=1, thread_name_prefix="session-roles-db"
    ) as pool:
        return pool.submit(lambda: ctx.run(fn, *args, **kwargs)).result()


def open_profile_persistence() -> Any:
    from persistence_assembly import open_persistence, profile_scope

    return open_persistence(profile_scope(home=get_hermes_home()), eager=True)


def call_with_persistence(fn: Callable[[Any], T], persistence: Any | None) -> T:
    """Use a caller-owned handle on this thread, or open one off the event loop."""
    if persistence is not None:
        return fn(persistence)

    def work() -> T:
        db = open_profile_persistence()
        try:
            return fn(db)
        finally:
            db.close()

    return _run_off_loop(work)


def resolve_lineage_root(session_id: str, persistence: Any | None = None) -> str:
    if not session_id:
        return ""

    def work(db: Any) -> str:
        try:
            chain = db.lineage.lineage(session_id)
        except Exception:
            logger.debug("session-roles lineage root lookup failed", exc_info=True)
            return session_id
        if not chain:
            return session_id
        root = str(chain[0])
        if root == session_id:
            try:
                rotated = db.lineage.tool_rotation_root(session_id)
            except Exception:
                logger.debug("session-roles rotation root lookup failed", exc_info=True)
                rotated = None
            if rotated:
                return str(rotated)
        return root

    return call_with_persistence(work, persistence)


def resolve_lineage_tip(root: str, persistence: Any | None = None) -> str:
    if not root:
        return ""

    def work(db: Any) -> str:
        try:
            tip = db.lineage.tip(root)
        except Exception:
            logger.debug("session-roles lineage tip lookup failed", exc_info=True)
            return root
        return str(tip) if tip else root

    return call_with_persistence(work, persistence)
