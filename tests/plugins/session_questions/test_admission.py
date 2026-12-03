"""The session-questions submit transaction and delivery walk (LLD § Atomic transaction, § Native
``(status, outcome)``, § In-process capacity notify)."""

from __future__ import annotations

import sys

import pytest

from .conftest import MODULE


def _item(question="Which path?", choices=("the short path", "the thorough path"), **overrides):
    item = {"question": question, "choices": list(choices), "multi_select": False}
    item.update(overrides)
    return item


def _secret(name="DEPLOY_KEY", kind="secret_env", facts=None):
    facts = facts or ({"name": name} if kind == "secret_env" else {"path": name})
    return {"question": f"Provide {name}?", "choices": None, "secret_kind": kind,
            "secret_facts": facts}


def _admission(plugin):
    import importlib
    import sys

    # ``import_module`` re-imports a submodule dropped from ``sys.modules`` without re-executing the
    # parent, so bind it to the plugin package once: its registries must outlive a test's fixtured
    # module object.
    module = importlib.import_module(MODULE + ".admission")
    sys.modules[MODULE].admission = module
    return module


class FakeCtx:
    """The plugin doors the walk uses, with no gateway and no store."""

    def __init__(self, status=None):
        self.status = status
        self.admit_results: list[dict] = []
        self.resolve_result: dict = {"ok": True, "receipt": {
            "status": "terminal", "outcome": "interrupted", "authority_epoch": 1}}
        self.admits: list[dict] = []
        self.resolves: list[dict] = []

    def owner_batch_status(self, session_id, request_id):
        return self.status

    async def admit_owner_batch(self, session_id, request_id, text):
        self.admits.append({"session_id": session_id, "request_id": request_id, "text": text})
        if self.admit_results:
            return self.admit_results.pop(0)
        return {"ok": True, "receipt": {"status": "queued", "outcome": None,
                                        "authority_epoch": 1}}

    async def resolve_owner_batch_unknown(self, session_id, request_id):
        self.resolves.append({"session_id": session_id, "request_id": request_id})
        self.status = {"status": "terminal", "outcome": "interrupted",
                       "owner_epoch": 1, "current_epoch": 1}
        return self.resolve_result


def _registered(store, session, items):
    return [result["id"] for result in store.register_many(session, items)]


@pytest.mark.asyncio
async def test_one_press_is_one_transaction_and_one_frozen_owner_input(plugin, store):
    admission = _admission(plugin)
    ids = _registered(store, "s1", [_item(), _item(question="Second?")])
    result = admission.submit_batch(store, "s1", "press-1", {
        "question_ids": ids,
        "answers": {ids[0]: "the short path", ids[1]: "yes"},
    })
    assert result["ok"] is True and result["created"] is True
    batch = result["batch"]
    assert batch["state"] == "committed"
    assert batch["question_ids"] == ids
    assert batch["frozen_text"] == (
        f"Session questions (2 answered):\n"
        f"- {ids[0]} Which path?: the short path\n"
        f"- {ids[1]} Second?: yes")
    assert [store.get(question_id)["state"] for question_id in ids] == ["submitted", "submitted"]

    replay = admission.submit_batch(store, "s1", "press-1", {
        "question_ids": ids, "answers": {ids[0]: "the short path", ids[1]: "yes"}})
    assert replay["ok"] is True and replay["created"] is False
    assert replay["batch"]["id"] == "press-1"

    conflict = admission.submit_batch(store, "s1", "press-1", {
        "question_ids": ids, "answers": {ids[0]: "the thorough path", ids[1]: "yes"}})
    assert conflict == {"ok": False, "kind": "conflict", "error": "admission_conflict"}


@pytest.mark.asyncio
async def test_overlapping_press_is_refused_whole_with_drafts_and_receipts_intact(plugin, store):
    admission = _admission(plugin)
    ids = _registered(store, "s1", [_item(question="Q1?"), _item(question="Q2?"),
                                    _item(question="Q3?")])
    store.save_draft(ids[1], "draft for two")
    store.save_draft(ids[2], "draft for three")
    first = admission.submit_batch(store, "s1", "press-a", {
        "question_ids": ids[:2], "answers": {ids[0]: "a1", ids[1]: "a2"}})
    assert first["ok"] is True

    refused = admission.submit_batch(store, "s1", "press-b", {
        "question_ids": ids[1:], "answers": {ids[1]: "a2", ids[2]: "a3"}})
    assert refused["ok"] is False
    assert refused["kind"] == "refused"
    assert refused["error"] == "nothing_sent"
    assert refused["settled_question_ids"] == [ids[1]]
    assert store.get(ids[1])["state"] == "submitted"
    assert store.get(ids[2])["state"] == "open"
    assert store.get(ids[2])["draft"] == "draft for three"
    assert store.get(ids[1])["draft"] == "draft for two"
    assert store.get_batch("press-b")["state"] == "refused"
    # The refusal is not a durable press that leaves its questions open as a batch: no second
    # committed batch exists, and the refused row keeps its own reason.
    assert store.get_batch("press-b")["refusal"] == "questions_not_open"


@pytest.mark.asyncio
async def test_secret_question_needs_a_matching_staged_receipt_and_no_value(plugin, store):
    admission = _admission(plugin)
    ids = _registered(store, "s1", [_item(question="Ordinary?"), _secret()])
    store.save_draft(ids[0], "draft")

    missing = admission.submit_batch(store, "s1", "press-secret-1", {
        "question_ids": ids, "answers": {ids[0]: "answer"}})
    assert missing["ok"] is False and missing["error"] == "nothing_sent"
    assert store.get(ids[1])["state"] == "open" and store.get(ids[1])["safe_receipt"] is None

    store.stage_receipt(ids[1], {"name": "DEPLOY_KEY"})
    raw_value = admission.submit_batch(store, "s1", "press-secret-2", {
        "question_ids": ids, "answers": {ids[0]: "answer", ids[1]: "sentinel-value-999"}})
    assert raw_value["ok"] is False
    assert "sentinel-value-999" not in str(store.get_batch("press-secret-2") or {})

    committed = admission.submit_batch(store, "s1", "press-secret-3", {
        "question_ids": ids, "answers": {ids[0]: "answer"}})
    assert committed["ok"] is True
    assert f"- {ids[1]} Provide DEPLOY_KEY?: DEPLOY_KEY stored" in committed["batch"]["frozen_text"]
    assert "sentinel-value-999" not in committed["batch"]["frozen_text"]


@pytest.mark.asyncio
async def test_busy_retry_of_a_handler_still_inside_is_not_yet_knowable(plugin, store, monkeypatch):
    admission = _admission(plugin)
    store_busy = sys.modules[MODULE + ".store"].StoreBusy

    def busy(*_args, **_kwargs):
        raise store_busy("busy")

    def _payload():
        ids = _registered(store, "s1", [_item()])
        return {"question_ids": ids, "answers": {ids[0]: "a"}}, ids

    admission._IN_FLIGHT.clear()
    for press_id, method in (("press-busy-read", "get_batch"),
                             ("press-busy-validate", "get"),
                             ("press-busy-commit", "commit_batch")):
        payload, _ids = _payload()
        with monkeypatch.context() as patch:
            patch.setattr(store, method, busy)
            admitted = admission.submit_batch(store, "s1", press_id, payload)
        assert admitted == {"ok": False, "kind": "refused", "error": "store_busy",
                            "reason": "store_busy"}, press_id
        assert store.get_batch(press_id) is None, press_id

    payload, _ids = _payload()
    # A busy store leaves the press uncommitted; the SAME press id retries and commits cleanly.
    retried = admission.submit_batch(store, "s1", "press-busy-commit", payload)
    assert retried["ok"] is True and retried["created"] is True
    assert store.get_batch("press-busy-commit")["state"] == "committed"

    payload, _ids = _payload()
    with monkeypatch.context() as patch:
        patch.setattr(store, "commit_batch", busy)
        with admission._IN_FLIGHT_LOCK:
            admission._IN_FLIGHT["press-busy-2"] = 1
        try:
            pending = admission.submit_batch(store, "s1", "press-busy-2", payload)
        finally:
            admission._IN_FLIGHT.clear()
    assert pending == {"ok": False, "kind": "pending", "error": "not_yet_knowable"}
    assert store.get_batch("press-busy-2") is None


@pytest.mark.asyncio
async def test_walk_retries_queue_full_under_the_same_batch_id_once(plugin, store):
    admission = _admission(plugin)
    ids = _registered(store, "s1", [_item()])
    assert admission.submit_batch(store, "s1", "press-full", {
        "question_ids": ids, "answers": {ids[0]: "a"}})["ok"] is True
    ctx = FakeCtx()
    ctx.admit_results = [{"ok": False, "reason": "queue_full"},
                         {"ok": True, "receipt": {"status": "queued", "outcome": None,
                                                  "authority_epoch": 1}}]

    await admission.run_delivery_walk(ctx, store, session_id="s1")
    assert store.get_batch("press-full")["state"] == "committed"
    assert store.get_batch("press-full")["native_status"] == "queue_full"

    await admission.run_delivery_walk(ctx, store, session_id="s1")
    assert [call["request_id"] for call in ctx.admits] == ["press-full", "press-full"]
    batch = store.get_batch("press-full")
    assert batch["state"] == "accepted"
    assert (batch["native_status"], batch["native_outcome"]) == ("queued", "")
    assert len(ctx.admits) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize(("status", "outcome", "state", "native"), [
    ("queued", None, "accepted", ("queued", "")),
    ("started", None, "accepted", ("started", "")),
    ("started", "steering", "accepted", ("started", "steering")),
    ("terminal", "steering", "accepted", ("terminal", "steering")),
    ("terminal", "completed", "delivered", ("terminal", "completed")),
    ("terminal", "interrupted", "stopped", ("terminal", "interrupted")),
    ("terminal", "rejected", "stopped", ("terminal", "rejected")),
    ("terminal", "failed", "stopped", ("terminal", "failed")),
    ("terminal", "steered", "delivered", ("terminal", "steered")),
    ("unknown", None, "unknown", ("unknown", "")),
])
async def test_native_status_outcome_table(plugin, store, status, outcome, state, native):
    admission = _admission(plugin)
    ids = _registered(store, "s1", [_item()])
    admission.submit_batch(store, "s1", "press-table", {
        "question_ids": ids, "answers": {ids[0]: "a"}})
    ctx = FakeCtx({"status": status, "outcome": outcome, "owner_epoch": 1, "current_epoch": 1})
    walk = await admission.run_delivery_walk(ctx, store, session_id="s1")
    assert ctx.admits == []
    assert walk[0]["state"] == state
    assert (walk[0]["native_status"], walk[0]["native_outcome"]) == native
    assert store.get(ids[0])["state"] == "submitted"


@pytest.mark.asyncio
async def test_terminal_cancelled_reopens_under_the_same_ids_and_retires_the_press(plugin, store):
    admission = _admission(plugin)
    ids = _registered(store, "s1", [_item(), _secret()])
    store.save_draft(ids[0], "kept draft")
    store.stage_receipt(ids[1], {"name": "DEPLOY_KEY"})
    admission.submit_batch(store, "s1", "press-cancel", {
        "question_ids": ids, "answers": {ids[0]: "a"}})
    ctx = FakeCtx({"status": "terminal", "outcome": "cancelled",
                   "owner_epoch": 1, "current_epoch": 1})
    walk = await admission.run_delivery_walk(ctx, store, session_id="s1")
    assert ctx.admits == []
    assert walk[0]["state"] == "cancelled"
    assert store.get(ids[0])["state"] == "open" and store.get(ids[0])["draft"] == "kept draft"
    assert store.get(ids[1])["state"] == "open"
    assert store.get(ids[1])["safe_receipt"] == {"name": "DEPLOY_KEY"}
    assert store.get_tombstone("batch", "press-cancel") is not None
    # A retired press id is a conflict, never a replay of the cancelled batch.
    again = admission.submit_batch(store, "s1", "press-cancel", {
        "question_ids": ids, "answers": {ids[0]: "a"}})
    assert again["ok"] is False


@pytest.mark.asyncio
async def test_foreign_epoch_started_row_becomes_unknown_and_is_not_re_admitted(plugin, store):
    admission = _admission(plugin)
    ids = _registered(store, "s1", [_item()])
    admission.submit_batch(store, "s1", "press-foreign", {
        "question_ids": ids, "answers": {ids[0]: "a"}})
    ctx = FakeCtx({"status": "started", "outcome": None,
                   "owner_epoch": 1, "current_epoch": 2})
    walk = await admission.run_delivery_walk(ctx, store, session_id="s1")
    assert ctx.admits == []
    assert walk[0]["state"] == "unknown"
    assert store.get(ids[0])["state"] == "submitted"


@pytest.mark.asyncio
async def test_load_walk_re_registers_env_names_only_from_staged_receipts(plugin, store, monkeypatch):
    from terminal_backends import env_passthrough

    admission = _admission(plugin)
    env_ids = _registered(store, "s1", [_secret()])
    file_ids = _registered(store, "s1", [_secret(name="/srv/secret", kind="secret_file")])
    store.stage_receipt(env_ids[0], {"name": "DEPLOY_KEY"})
    store.stage_receipt(file_ids[0], {"path": "/srv/secret"})
    recorded: list[list[str]] = []
    monkeypatch.setattr(env_passthrough, "register_env_passthrough",
                        lambda names: recorded.append(list(names)))

    ctx = FakeCtx()
    await admission.run_delivery_walk(ctx, store, load=True)
    assert recorded == [["DEPLOY_KEY"]]
    assert ctx.admits == []


@pytest.mark.asyncio
async def test_resolve_unknown_clears_the_line_without_a_second_admit(plugin, store):
    admission = _admission(plugin)
    ids = _registered(store, "s1", [_item()])
    admission.submit_batch(store, "s1", "press-unknown", {
        "question_ids": ids, "answers": {ids[0]: "a"}})
    ctx = FakeCtx({"status": "unknown", "outcome": None, "owner_epoch": 1, "current_epoch": 1})
    result = await admission.resolve_unknown_batch(ctx, store, "s1", "press-unknown")
    assert result["ok"] is True
    assert result["batch"]["state"] == "stopped"
    assert ctx.resolves == [{"session_id": "s1", "request_id": "press-unknown"}]
    assert ctx.admits == []
    assert store.get(ids[0])["state"] == "submitted"


def test_install_no_ops_outside_a_gateway_without_opening_the_store(plugin, hermes_home, monkeypatch):
    admission = _admission(plugin)
    from gateway import session_owner_batch as seam
    monkeypatch.setattr(seam, "gateway_runner", lambda: None)

    class Ctx:
        def register_owner_batch_notify(self, callback):
            raise AssertionError("must not register outside a gateway")

    assert admission.install(Ctx()) is False
    assert not (hermes_home / "plugin-data" / "session-questions").exists()


@pytest.mark.asyncio
async def test_terminal_steering_stays_accepted_and_keeps_reading_the_ledger(plugin, store):
    admission = _admission(plugin)
    ids = _registered(store, "s1", [_item()])
    admission.submit_batch(store, "s1", "press-steer", {
        "question_ids": ids, "answers": {ids[0]: "a"}})
    ctx = FakeCtx({"status": "terminal", "outcome": "steering", "owner_epoch": 1,
                   "current_epoch": 1, "admission_id": "adm-steer"})
    [walked] = await admission.run_delivery_walk(ctx, store, session_id="s1")
    assert (walked["state"], walked["native_status"], walked["native_outcome"]) == (
        "accepted", "terminal", "steering")
    assert walked["admission_id"] == "adm-steer"
    assert store.get(ids[0])["state"] == "submitted", "steering is not Sent"

    # revert_steer: queued again is the same batch, still not Sent.
    ctx.status = {"status": "queued", "outcome": None, "owner_epoch": 1, "current_epoch": 1}
    [walked] = await admission.run_delivery_walk(ctx, store, session_id="s1")
    assert (walked["state"], walked["native_status"]) == ("accepted", "queued")

    # The claim settles it: only then the batch leaves the in-flight set as delivered.
    ctx.status = {"status": "terminal", "outcome": "steered", "owner_epoch": 1, "current_epoch": 1}
    [walked] = await admission.run_delivery_walk(ctx, store, session_id="s1")
    assert (walked["state"], walked["native_outcome"]) == ("delivered", "steered")


@pytest.mark.asyncio
async def test_stale_cancel_never_reopens_a_question_a_newer_batch_holds(plugin, store):
    admission = _admission(plugin)
    ids = _registered(store, "s1", [_item()])
    admission.submit_batch(store, "s1", "press-old", {
        "question_ids": ids, "answers": {ids[0]: "a"}})
    stale = store.get_batch("press-old")  # the snapshot walk A holds
    ctx = FakeCtx({"status": "terminal", "outcome": "cancelled", "owner_epoch": 1, "current_epoch": 1})
    [walked] = await admission.run_delivery_walk(ctx, store, session_id="s1")
    assert walked["state"] == "cancelled"
    assert store.get(ids[0])["state"] == "open"

    # A newer press commits the same question and stays in flight: the race is a stale cancel of
    # press-old landing while press-new still owns the question.
    recommitted = admission.submit_batch(store, "s1", "press-new", {
        "question_ids": ids, "answers": {ids[0]: "b"}})
    assert recommitted["ok"] is True
    assert store.get(ids[0])["state"] == "submitted"

    # Walk A's stale snapshot must leave press-new's question untouched.
    stale_result = admission._apply_native(store, stale, {
        "status": "terminal", "outcome": "cancelled", "owner_epoch": 1, "current_epoch": 1})
    assert stale_result["state"] == "cancelled"
    assert store.get(ids[0])["state"] == "submitted"
    assert store.get_batch("press-new")["state"] == "committed"
    assert store.get_batch("press-old")["state"] == "cancelled"


@pytest.mark.asyncio
async def test_file_secret_line_is_the_template_format(plugin, store):
    admission = _admission(plugin)
    facts = {"path": "/srv/app/secret", "mode": "600", "owner": "app", "group": "app"}
    ids = _registered(store, "s1", [_secret(name="/srv/app/secret", kind="secret_file", facts=facts)])
    store.stage_receipt(ids[0], {"path": "/srv/app/secret", "mode": "600", "owner": "app",
                                 "group": "app"})
    committed = admission.submit_batch(store, "s1", "press-file", {
        "question_ids": ids, "answers": {}})
    assert committed["ok"] is True
    assert committed["batch"]["frozen_text"] == (
        f"Session questions (1 answered):\n"
        f"- {ids[0]} Provide /srv/app/secret?: saved to /srv/app/secret (600, app:app)")
