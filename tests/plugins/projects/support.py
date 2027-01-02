"""Deterministic trial harness helpers for the projects plugin tests."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Optional

from plugins.projects.hooks import ProjectsHooks
from plugins.projects.service import ProjectService


class FakeTransport:
    """Deterministic intercom-like keyed queue with failure and lost-receipt injection."""

    def __init__(self) -> None:
        self.wakes: list[dict[str, object]] = []
        self.deliver_calls: list[dict[str, object]] = []
        self.admitted: dict[str, str] = {}
        self.fail_next = False
        self.fail_all = False
        self.lost_receipt = False
        self.lookup_overrides: dict[str, dict[str, object]] = {}

    def deliver(self, target, text, submission_id, *, key, unless_closed_by_user=True):
        self.deliver_calls.append({
            "target": target, "submission_id": submission_id, "key": key,
            "unless_closed_by_user": unless_closed_by_user, "text": text,
        })
        if self.fail_all or self.fail_next:
            if self.fail_next:
                self.fail_next = False
            if self.lost_receipt:
                self.lost_receipt = False
                self.admitted.setdefault(submission_id, f"adm-{submission_id}")
            return {"ok": False, "error": "owner-restarting"}
        if submission_id in self.admitted:
            return {"ok": True, "admission_id": self.admitted[submission_id]}
        self.admitted[submission_id] = f"adm-{submission_id}"
        self.wakes.append({
            "target": target, "submission_id": submission_id, "key": key,
            "unless_closed_by_user": unless_closed_by_user, "text": text,
        })
        return {
            "ok": True, "admission_id": self.admitted[submission_id],
            "intercom_message_id": f"msg-{submission_id}",
        }

    def lookup_admission(self, target, submission_id):
        if submission_id in self.lookup_overrides:
            return self.lookup_overrides[submission_id]
        if submission_id in self.admitted:
            return {"outcome": "found", "admission_id": self.admitted[submission_id]}
        return {"outcome": "proven_not_found"}


class Trial:
    """Isolated project service + fake transport + hook injector."""

    def __init__(
        self, tmp_path: Path, *, owner_lookup: Optional[dict[str, str]] = None,
        project_lookup: Optional[dict[str, dict[str, Any]]] = None,
    ) -> None:
        self.transport = FakeTransport()
        self.injected: list[str] = []
        self.lineage: dict[str, str] = {}
        self.owner_lookup = owner_lookup or {}
        self.project_lookup = project_lookup or {}
        self.service = ProjectService(
            tmp_path / "profile" / "plugin-data" / "projects",
            transport=self.transport,
            lineage_lookup=lambda sid: (self.lineage.get(sid, sid),),
            owner_lookup=lambda pid: self.owner_lookup.get(pid),
            project_lookup=lambda pid: self.project_lookup.get(pid),
            profile_home=tmp_path / "profile",
        )
        self.hooks = ProjectsHooks(self.service, inject=self._inject)

    def _inject(self, text: str) -> bool:
        self.injected.append(text)
        return True

    def assign(self, parent: str, assignee: str, outcome: str, assignment_id: str = "", **kw):
        project_id = kw.pop("project_id", "p1")
        return self.service.assign(
            parent, assignee_root=assignee, outcome=outcome,
            assignment_id=assignment_id, project_id=project_id, **kw,
        )

    def turn_in(self, worker: str, outcome: str, **kw):
        kw.setdefault("request_completion", lambda *_a, **_k: True)
        return self.service.turn_in(worker, outcome=outcome, **kw)
