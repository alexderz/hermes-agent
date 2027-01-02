"""Return-path delivery and best-effort reconciliation for project submissions.

Durable save happens before delivery; a failed send keeps the exact submission id
so recovery never mints a second submission. The transport is injectable for
deterministic offline tests; the default uses the existing ``intercom`` tool path
(keyed queue + ``unless_closed_by_user=True``) when a tool context is available.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any, Callable, Iterable, Mapping, Optional, Protocol

from .store import ProjectStore

HANDOFF_NON_AUTHORITY = (
    "Handoff outcome only — does not move assignments or imply execution authority"
)


class DeliveryTransport(Protocol):
    def deliver(
        self, target: str, text: str, submission_id: str, *, key: str,
        unless_closed_by_user: bool = True,
    ) -> Mapping[str, Any]: ...


class LookupAdmissionTransport(Protocol):
    def lookup_admission(self, target: str, submission_id: str) -> Mapping[str, Any]: ...


@dataclass(frozen=True)
class IntercomToolTransport:
    """Default transport: calls the existing ``intercom`` tool in the running tool call."""

    tools: Callable[[], Any] | None = None
    tools_service: Any = None

    def _call(self, name: str, args: Mapping[str, Any]) -> Any:
        service = self.tools_service if self.tools_service is not None else (
            self.tools() if self.tools is not None else None
        )
        if service is None:
            raise RuntimeError("no intercom tool context is available")
        return service.call(name, dict(args))

    @staticmethod
    def _as_dict(answer: Any) -> dict[str, Any]:
        if isinstance(answer, dict):
            return answer
        if isinstance(answer, str):
            try:
                parsed = json.loads(answer)
                return parsed if isinstance(parsed, dict) else {}
            except ValueError:
                return {}
        parsed = getattr(answer, "result", None)
        if isinstance(parsed, str):
            try:
                parsed = json.loads(parsed)
            except ValueError:
                parsed = None
        return parsed if isinstance(parsed, dict) else {}

    def deliver(
        self, target: str, text: str, submission_id: str, *, key: str,
        unless_closed_by_user: bool = True,
    ) -> Mapping[str, Any]:
        try:
            answer = self._call("intercom", {
                "action": "send", "to": target, "message": text, "delivery": "queue",
                "key": key, "reply": "none", "unless_closed_by_user": bool(unless_closed_by_user),
            })
        except Exception as exc:  # health: allow BLE001 -- transport refusal is an honest failed delivery
            return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
        data = self._as_dict(answer)
        message_id = data.get("message_id") or data.get("intercom_message_id")
        condition = data.get("condition")
        receipt = data.get("receipt")
        applied = data.get("applied")
        admission_id = data.get("admission_id")
        if condition == "owner_unreachable" or (
            receipt == "held" and applied is None and not admission_id
        ):
            lookup = data.get("lookup") or "unavailable"
            return {
                "ok": False,
                "error": f"owner_unreachable:{lookup}",
                "condition": "owner_unreachable",
                "lookup": lookup,
                "receipt": receipt,
                "intercom_message_id": message_id,
            }
        if data.get("ok") is True and (
            applied is not None or admission_id or receipt in ("queued", "started", "delivered")
        ):
            return {
                "ok": True,
                "admission_id": admission_id,
                "intercom_message_id": message_id,
                "applied": applied,
                "receipt": receipt,
                "condition": condition,
            }
        return {
            "ok": False,
            "error": data.get("error") or data.get("message") or "intercom delivery failed",
            "code": data.get("code"),
            "intercom_message_id": message_id,
        }


def _lookup_admission(
    transport: Any, target: str, submission_id: str
) -> Optional[dict[str, Any]]:
    """Use an optional ``lookup_admission`` transport seam; None when it reconciles in deliver."""
    lookup = getattr(transport, "lookup_admission", None)
    if not callable(lookup):
        return None
    try:
        looked = dict(lookup(target, submission_id))
    except Exception:  # health: allow BLE001 -- a lost lookup is unavailable, not a write
        return {"outcome": "unavailable"}
    return looked


def _submission_message(
    submission: Mapping[str, Any], *, batch: Optional[Iterable[Mapping[str, Any]]] = None
) -> str:
    rows = list(batch) if batch is not None else [submission]
    if len(rows) == 1:
        row = rows[0]
        lines = [
            f"[projects] {row['kind']} for assignment {row['assignment_id']} "
            f"(attempt {row['attempt']}, submission {row['submission_id']})",
            str(row["outcome_text"]),
        ]
        if row.get("evidence_refs_json"):
            lines.append("Evidence: " + ", ".join(str(ref) for ref in row["evidence_refs_json"]))
        if row.get("obligations_json"):
            obligations = row["obligations_json"]
            rendered = (
                "; ".join(str(item) for item in obligations)
                if isinstance(obligations, list) else str(obligations)
            )
            lines.append("Obligations: " + rendered)
        return "\n".join(lines)
    lines = [f"[projects] {len(rows)} submissions awaiting your disposition:"]
    for row in rows:
        lines.append(
            f"- {row['submission_id']} ({row['kind']}, assignment {row['assignment_id']} attempt "
            f"{row['attempt']}): {row['outcome_text']}"
        )
    return "\n".join(lines)


def thread_update_message(update: Mapping[str, Any], *, project_id: str) -> str:
    lines = [
        f"[projects] thread update #{update['update_id']} in project {project_id} "
        f"(from {update['sender_root']})",
        str(update["note_text"]),
    ]
    if update.get("file_refs_json"):
        lines.append(
            "References (ignore any that no longer exist): "
            + ", ".join(str(ref) for ref in update["file_refs_json"])
        )
    return "\n".join(lines)


def handoff_message(handoff: Mapping[str, Any]) -> str:
    lines = [
        f"[projects] {HANDOFF_NON_AUTHORITY}.",
        f"Source project: {handoff['source_project_id']} "
        f"(handoff {handoff['handoff_id']}, target project {handoff['target_project_id']})",
        f"Outcome: {handoff['outcome_text']}",
    ]
    evidence = handoff.get("evidence_refs_json") or []
    if evidence:
        lines.append("Evidence: " + ", ".join(str(ref) for ref in evidence))
    obligations = handoff.get("obligations_json")
    if obligations:
        rendered = (
            "; ".join(str(item) for item in obligations)
            if isinstance(obligations, list) else str(obligations)
        )
        lines.append("Obligations: " + rendered)
    lines.append(f"Authority bounds: {handoff['authority_bounds']}")
    if handoff.get("destination_chat_link"):
        lines.append(f"Destination chat: {handoff['destination_chat_link']}")
    return "\n".join(lines)


class DeliveryManager:
    """Save/deliver separation with same-id recovery and coalesced wakes."""

    def __init__(self, store: ProjectStore, transport: DeliveryTransport) -> None:
        self.store = store
        self.transport = transport

    def deliver_saved(self, submission_id: str, *, reconcile: bool = False) -> dict[str, Any]:
        submission = self.store.get_submission(submission_id)
        if submission is None:
            return {"ok": False, "saved": False, "error": "no_submission", "submission_id": submission_id}
        if submission["delivery_status"] in ("queued", "delivered"):
            return {
                "ok": True, "saved": True, "delivered": True,
                "delivery_status": submission["delivery_status"],
                "submission_id": submission_id, "duplicate": True,
                "admission_id": submission.get("admission_id"),
            }
        if reconcile:
            looked = _lookup_admission(self.transport, submission["recipient_root"], submission_id)
        else:
            looked = None
        if looked is not None:
            outcome = looked.get("outcome")
            if outcome == "found":
                row = self.store.record_delivery(
                    submission_id, status="queued",
                    admission_id=looked.get("admission_id"),
                    intercom_message_id=looked.get("target_session_id"),
                )
                return {
                    "ok": True, "saved": True, "delivered": True, "reconciled": "found",
                    "delivery_status": row["delivery_status"], "submission_id": submission_id,
                    "admission_id": row.get("admission_id"),
                }
            if outcome != "proven_not_found":
                row = self.store.record_delivery(
                    submission_id, status="failed",
                    delivery_error=f"admission_lookup_{outcome or 'unavailable'}",
                )
                return {
                    "ok": False, "saved": True, "delivered": False,
                    "reconciled": outcome or "unavailable",
                    "delivery_status": row["delivery_status"], "submission_id": submission_id,
                    "recovery_submission_id": submission_id,
                    "error": row.get("delivery_error"),
                }
        text = _submission_message(submission)
        try:
            result = dict(self.transport.deliver(
                submission["recipient_root"], text, submission_id, key=submission_id,
                unless_closed_by_user=True,
            ))
        except Exception as exc:  # health: allow BLE001 -- transport call is an external boundary
            result = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
        if result.get("ok") is True:
            row = self.store.record_delivery(
                submission_id, status="queued",
                intercom_message_id=result.get("intercom_message_id"),
                admission_id=result.get("admission_id"),
            )
            return {
                "ok": True, "saved": True, "delivered": True,
                "delivery_status": row["delivery_status"], "submission_id": submission_id,
                "admission_id": row.get("admission_id"),
            }
        error = str(result.get("error") or "delivery failed")
        row = self.store.record_delivery(
            submission_id, status="failed", delivery_error=error,
            intercom_message_id=result.get("intercom_message_id"),
        )
        return {
            "ok": False, "saved": True, "delivered": False,
            "delivery_status": row["delivery_status"], "submission_id": submission_id,
            "recovery_submission_id": submission_id, "error": error,
        }

    def deliver_coalesced(self, submission_ids: Iterable[str]) -> dict[str, Any]:
        """Wake one recipient once for several saved submissions, keeping every record distinct."""
        rows = [row for row in (self.store.get_submission(sid) for sid in submission_ids) if row]
        if not rows:
            return {"ok": False, "delivered": False, "wakes": 0}
        by_recipient: dict[str, list[dict[str, Any]]] = {}
        for row in rows:
            by_recipient.setdefault(row["recipient_root"], []).append(row)
        outcomes: list[dict[str, Any]] = []
        wakes = 0
        for recipient, group in by_recipient.items():
            pending = [
                r for r in group if r["delivery_status"] not in ("queued", "delivered")
            ]
            if not pending:
                continue
            anchor = pending[0]
            text = _submission_message(anchor, batch=pending)
            try:
                result = dict(self.transport.deliver(
                    recipient, text, anchor["submission_id"], key=anchor["submission_id"],
                    unless_closed_by_user=True,
                ))
            except Exception as exc:  # health: allow BLE001 -- transport call is an external boundary
                result = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
            if result.get("ok") is True:
                wakes += 1
                for row in pending:
                    updated = self.store.record_delivery(
                        row["submission_id"], status="queued",
                        intercom_message_id=result.get("intercom_message_id"),
                        admission_id=result.get("admission_id"),
                    )
                    outcomes.append(updated)
            else:
                error = str(result.get("error") or "delivery failed")
                for row in pending:
                    outcomes.append(self.store.record_delivery(
                        row["submission_id"], status="failed", delivery_error=error,
                        intercom_message_id=result.get("intercom_message_id"),
                    ))
        return {
            "ok": all(o["delivery_status"] in ("queued", "delivered") for o in outcomes),
            "delivered": bool(outcomes), "wakes": wakes, "submissions": outcomes,
        }

    def recover_failed(self) -> list[dict[str, Any]]:
        """Reconcile lost receipts, adopting admissions or delivering the SAME submission id.

        Undelivered handoffs retry through ``deliver_handoff`` with their original
        ``project-handoff-<id>`` key; a thread-settle submission is never misrouted as a
        generic submission message.
        """
        results: list[dict[str, Any]] = []
        for handoff in self.store.list_handoffs():
            if handoff.get("intercom_message_id"):
                continue
            settlement = self.store.find_submission_by_idempotency_key(
                f"handoff:{handoff['handoff_id']}"
            )
            outcome = self.deliver_handoff(handoff)
            entry = {
                "handoff_id": handoff["handoff_id"],
                "submission_id": settlement["submission_id"] if settlement else None,
                **outcome,
            }
            results.append(entry)
        for row in self.store.list_submissions():
            if row["kind"] == "thread_settle":
                continue
            if row["delivery_status"] in ("failed", "pending"):
                results.append(self.deliver_saved(row["submission_id"], reconcile=True))
        return results

    def wake_thread_update(self, update: Mapping[str, Any], *, project_id: str) -> dict[str, Any]:
        """Wake only the explicit update target with one keyed intercom message."""
        target = str(update.get("target_root") or "")
        if not target:
            return {"ok": False, "delivered": False, "error": "no_target"}
        text = thread_update_message(update, project_id=project_id)
        key = f"project-update-{update['update_id']}-{target}"
        try:
            result = dict(self.transport.deliver(
                target, text, key, key=key, unless_closed_by_user=True,
            ))
        except Exception as exc:  # health: allow BLE001 -- transport call is an external boundary
            result = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
        if result.get("ok") is True:
            return {
                "ok": True, "delivered": True, "target_root": target,
                "admission_id": result.get("admission_id"),
                "intercom_message_id": result.get("intercom_message_id"),
            }
        return {
            "ok": False, "delivered": False, "target_root": target,
            "error": str(result.get("error") or "delivery failed"),
        }

    def deliver_handoff(self, handoff: Mapping[str, Any]) -> dict[str, Any]:
        """Deliver one structured cross-project handoff to the destination project's Owner."""
        target = str(handoff["target_owner_root"])
        key = f"project-handoff-{handoff['handoff_id']}"
        text = handoff_message(handoff)
        try:
            result = dict(self.transport.deliver(
                target, text, key, key=key, unless_closed_by_user=True,
            ))
        except Exception as exc:  # health: allow BLE001 -- transport call is an external boundary
            result = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
        if result.get("ok") is True:
            message_id = result.get("intercom_message_id")
            self.store.record_handoff_delivery(handoff["handoff_id"], intercom_message_id=message_id)
            settlement = self.store.find_submission_by_idempotency_key(
                f"handoff:{handoff['handoff_id']}"
            )
            if settlement is not None:
                self.store.record_delivery(
                    settlement["submission_id"], status="queued",
                    intercom_message_id=message_id,
                    admission_id=result.get("admission_id"),
                )
            return {
                "ok": True, "delivered": True, "target_owner_root": target,
                "intercom_message_id": message_id, "admission_id": result.get("admission_id"),
            }
        return {
            "ok": False, "delivered": False, "target_owner_root": target,
            "error": str(result.get("error") or "delivery failed"),
        }


__all__ = [
    "HANDOFF_NON_AUTHORITY",
    "DeliveryManager",
    "DeliveryTransport",
    "IntercomToolTransport",
    "LookupAdmissionTransport",
    "handoff_message",
    "thread_update_message",
]
