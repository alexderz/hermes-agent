"""Owner-batch admission seam: the actor and payload it commits, its refusals, and the notify.

The seam is the only path a question batch takes into the session FIFO. These tests drive a real
``SessionAuthority`` over a throwaway profile, so the admission ledger, queue cap and claim paths
are the production ones; the plugin's own walk is covered in
``tests/plugins/session_questions/test_admission.py``.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest

from gateway import session_finite
from gateway import session_owner_batch as seam
from gateway.session_authority import LiveSession, SessionAuthority, admission_row
from gateway.session_contract import SessionActor, SessionRef, Submission
from persistence.authority.vocabulary import ADMISSION_QUEUE_MAX
from tests.fixtures.storage_holder import raw_holder
from tests.fixtures.storage_seed import seed_session
from tests.gateway.fixtures.storage_handles import storage_handle

SOLVER = "owner-subject"
SESSION = "s"


def _authority(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    persistence = storage_handle(tmp_path)
    seed_session(persistence, SESSION, "test")
    epoch = persistence.runtime.begin_epoch(instance_id="current")
    runner = SimpleNamespace(_draining=False, config=SimpleNamespace(multiplex_profiles=False),
                             _adapter_for_source=lambda source: None)
    authority = SessionAuthority(runner, profile_id="owned", instance_id="current", epoch=epoch,
                                 persistence=persistence)
    runner.session_authority = authority
    authority.sessions[SESSION] = LiveSession(SimpleNamespace(platform=None, user_id=SOLVER), "route")
    monkeypatch.setattr(authority, "_schedule", lambda ref: None)
    monkeypatch.setattr(seam, "gateway_runner", lambda: runner)
    monkeypatch.setattr(seam, "host_owner_subject", lambda: SOLVER)
    return storage_handle(tmp_path), authority, persistence


def _submit(authority, request_id, text=None):
    return authority.submit(
        SessionActor(SOLVER, "owned", frozenset({"session:submit"}), "cli"),
        Submission(request_id=request_id, ref=SessionRef("owned", SESSION),
                   payload={"text": text or request_id}, intent="queue"))


def _row(persistence, request_id):
    return admission_row(persistence.admissions.find(
        principal_id=SOLVER, session_id=SESSION, request_id=request_id))


@pytest.mark.asyncio
async def test_seam_admits_hidden_queued_owner_input_with_no_caller_fields(tmp_path, monkeypatch):
    db, _auth, persistence = _authority(tmp_path, monkeypatch)
    with db:
        result = await seam.admit_owner_batch(SESSION, "press-1", "Session questions (1 answered):\n- q a",
                                              profile_home=str(tmp_path))
        assert result["ok"] is True
        assert result["receipt"]["status"] == "queued"
        row = _row(persistence, "press-1")
        assert row["principal_id"] == SOLVER
        assert row["intent"] == "queue"
        assert row["payload"]["display_v1"] == {"kind": "hidden"}
        assert "title_preview" not in row["payload"]
        assert set(row["payload"]) == {"text", "display_v1"}
        assert row["payload"]["text"].startswith("Session questions")

        # The exact durable identity replays; a different frozen text is a conflict under the same id.
        replay = await seam.admit_owner_batch(SESSION, "press-1",
                                              "Session questions (1 answered):\n- q a",
                                              profile_home=str(tmp_path))
        assert replay["receipt"]["admission_id"] == result["receipt"]["admission_id"]
        refused = await seam.admit_owner_batch(SESSION, "press-1", "different text",
                                               profile_home=str(tmp_path))
        assert refused["ok"] is False and refused["reason"] == "admission_conflict"
        assert "request id" in refused["detail"]


@pytest.mark.asyncio
async def test_seam_refuses_without_authority_and_while_draining(tmp_path, monkeypatch):
    db, authority, persistence = _authority(tmp_path, monkeypatch)
    with db:
        monkeypatch.setattr(seam, "gateway_runner", lambda: None)
        assert await seam.admit_owner_batch(SESSION, "press-no-gateway", "text") == {
            "ok": False, "reason": "no_authority"}
        monkeypatch.setattr(seam, "gateway_runner", lambda: authority.runner)
        authority.runner._draining = True
        result = await seam.admit_owner_batch(SESSION, "press-draining", "text",
                                              profile_home=str(tmp_path))
        assert result == {"ok": False, "reason": "runtime_draining"}
        assert _row(persistence, "press-draining") is None


@pytest.mark.asyncio
async def test_seam_refuses_queue_full_and_the_notify_retries_the_same_id_once(tmp_path, monkeypatch):
    db, authority, persistence = _authority(tmp_path, monkeypatch)
    seen = []
    release = authority.register_capacity_notify(seen.append)
    try:
        with db:
            for index in range(ADMISSION_QUEUE_MAX):
                await _submit(authority, f"fill-{index}")
            result = await seam.admit_owner_batch(SESSION, "press-full", "batch text",
                                                  profile_home=str(tmp_path))
            assert result == {"ok": False, "reason": "queue_full"}
            assert _row(persistence, "press-full") is None

            # One ordinary queued admission leaves the queue: the notify fires and the same batch id
            # now admits exactly once.
            head = _row(persistence, "fill-0")
            await authority.cancel_queued(
                SessionActor(SOLVER, "owned", frozenset({"session:submit", "session:control"}), "cli"),
                SessionRef("owned", SESSION), head["admission_id"])
            assert seen, "cancelling the head must notify the plugin walk"
            retried = await seam.admit_owner_batch(SESSION, "press-full", "batch text",
                                                   profile_home=str(tmp_path))
            assert retried["ok"] is True
            assert _row(persistence, "press-full")["request_id"] == "press-full"
            assert len([row for row in persistence.admissions.list(
                session_id=SESSION, pending_only=False) if row.request_id == "press-full"]) == 1
    finally:
        release()


@pytest.mark.asyncio
async def test_status_and_resolve_unknown_do_not_mint_a_second_admit(tmp_path, monkeypatch):
    db, authority, persistence = _authority(tmp_path, monkeypatch)
    with db:
        admitted = await seam.admit_owner_batch(SESSION, "press-unknown", "batch text",
                                                profile_home=str(tmp_path))
        record = _row(persistence, "press-unknown")
        raw_holder(persistence)._execute_write(lambda conn: conn.execute(
            "UPDATE session_admissions SET status='unknown', generation=1 "
            "WHERE request_id='press-unknown'"))
        info = seam.admission_record(SESSION, "press-unknown", profile_home=str(tmp_path))
        assert (info["status"], info["outcome"]) == ("unknown", None)
        assert info["owner_epoch"] == authority.epoch

        resolved = await seam.resolve_unknown_batch(SESSION, "press-unknown",
                                                    profile_home=str(tmp_path))
        assert resolved["ok"] is True, resolved
        assert resolved["receipt"]["status"] == "terminal"
        rows = [row for row in persistence.admissions.list(session_id=SESSION, pending_only=False)
                if row.request_id == "press-unknown"]
        assert len(rows) == 1
        assert rows[0].admission_id == record["admission_id"]
        assert (rows[0].status, rows[0].outcome) == ("terminal", "interrupted")
        assert admitted["receipt"]["status"] == "queued"


@pytest.mark.asyncio
async def test_capacity_notify_fires_on_claim_and_settle_and_a_bug_cannot_break_the_drain(tmp_path, monkeypatch):
    db, authority, persistence = _authority(tmp_path, monkeypatch)

    def exploding(_session_id):
        raise RuntimeError("plugin bug")

    seen = []
    release = authority.register_capacity_notify(lambda session_id: (seen.append(session_id), exploding(session_id)))
    monkeypatch.setattr(authority, "_schedule",
                        lambda ref: SessionAuthority._schedule(authority, ref))
    executed = []

    async def execute(_authority, _ref, row):
        executed.append(row["request_id"])
        return "done"

    monkeypatch.setattr(session_finite, "execute_finite_admission", execute)
    try:
        with db:
            await _submit(authority, "press-drain")
            task = authority.sessions[SESSION].task
            assert task is not None
            await asyncio.wait_for(task, 5)
            assert executed == ["press-drain"]
            statuses = {row.request_id: (row.status, row.outcome) for row in persistence.admissions.list(
                session_id=SESSION, pending_only=False)}
            assert statuses["press-drain"] == ("terminal", "completed")
            # Claim and settle both notified, and each raise was contained to its own call site.
            assert len(seen) >= 2
    finally:
        release()


# ── the plugin's cold-start attach and commit scheduling ─────────────────────


def _plugin_store(home):
    """The bundled plugin's store, loaded the way the plugin loader loads it (by path), once per process."""
    import importlib.util
    import sys

    name = "session_questions_g2_cold"
    if name not in sys.modules:
        plugin_dir = Path(__file__).resolve().parents[2] / "plugins" / "session-questions"
        spec = importlib.util.spec_from_file_location(
            name, plugin_dir / "__init__.py", submodule_search_locations=[str(plugin_dir)])
        module = importlib.util.module_from_spec(spec)
        sys.modules[name] = module
        spec.loader.exec_module(module)
    module = sys.modules[name]
    admission = sys.modules.get(name + ".admission") or importlib.import_module(name + ".admission")
    module.admission = admission  # bound on the package: keeps its registries alive across tests
    return module, admission, sys.modules[name + ".store"]


class _Doors:
    """The ``ctx`` doors ``install`` and the walk read, recorded instead of admitted."""

    def __init__(self, status=None):
        self.status = status
        self.admits = []
        self.resolved = []
        self.unload = []

    def register_tool(self, **kwargs):
        return None

    def register_owner_batch_notify(self, callback):
        self.notify = callback
        return object()



    def on_unload(self, callback):
        self.unload.append(callback)

    def owner_batch_status(self, session_id, request_id):
        return self.status

    async def admit_owner_batch(self, session_id, request_id, text):
        self.admits.append(request_id)
        return {"ok": True, "receipt": {"admission_id": "a-" + request_id, "status": "queued",
                                        "outcome": None, "authority_epoch": 1}}


def _real_ctx(home):
    """A real ``PluginContext`` whose manager only resolves this profile's home and ledger."""
    from hermes_cli.plugins_context import PluginContext
    from hermes_cli.plugins_manifest import PluginManifest

    manager = SimpleNamespace(
        home_path=Path(home),
        _track_registration=lambda *args, **kwargs: SimpleNamespace(dispose=lambda: None),
    )
    return PluginContext(PluginManifest(name="session-questions", source="bundled"), manager)


class _TrackedPluginManager:
    """``PluginManager``'s ledger shape: registrations dispose in reverse acquisition order."""

    def __init__(self, home):
        self.home_path = Path(home)
        self.registrations: list[SimpleNamespace] = []

    def _track_registration(self, manifest, kind, key, release, *, persistent=False):
        entry = SimpleNamespace(kind=kind, key=key, release=release, disposed=False)
        self.registrations.append(entry)

        def dispose():
            if not entry.disposed:
                entry.disposed = True
                entry.release()
        return SimpleNamespace(dispose=dispose)

    def unload(self):
        for entry in reversed(self.registrations):
            if not entry.disposed:
                entry.disposed = True
                entry.release()


def _tracked_ctx(home):
    from hermes_cli.plugins_context import PluginContext
    from hermes_cli.plugins_manifest import PluginManifest

    manager = _TrackedPluginManager(home)
    return PluginContext(PluginManifest(name="session-questions", source="bundled"), manager), manager


async def _settle_task_work():
    """Run the loop until every task it spawned has settled."""
    for _ in range(50):
        await asyncio.sleep(0.01)
        pending = [task for task in asyncio.all_tasks()
                   if task is not asyncio.current_task() and not task.done()]
        if not pending:
            return
    raise AssertionError(f"the gateway loop's scheduled work did not settle: {pending}")


def _tree(root):
    return sorted((str(path.relative_to(root)), path.stat().st_size)
                  for path in Path(root).rglob("*") if path.is_file())


def _flush(loop):
    """Run the loop until its ready callbacks and the tasks they spawned have settled."""
    for _ in range(50):
        loop.run_until_complete(asyncio.sleep(0.01))
        pending = [task for task in asyncio.all_tasks(loop) if not task.done()]
        if not pending:
            return
    raise AssertionError(f"the gateway loop's scheduled work did not settle: {pending}")


@pytest.fixture
def cold_start(tmp_path, monkeypatch):
    """A gateway process with a runner but no authority yet, the plugin's seams mocked."""
    from gateway import session_owner_batch as seam
    from gateway.session_authorities import SessionAuthorities

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    module, admission, store_module = _plugin_store(tmp_path)
    from gateway.config import GatewayConfig
    from gateway.session import SessionStore

    loop = asyncio.new_event_loop()
    authorities = SessionAuthorities(tmp_path)
    runner = SimpleNamespace(_draining=False, session_authorities=authorities,
                             session_store=SessionStore(tmp_path / "sessions", GatewayConfig()),
                             config=SimpleNamespace(multiplex_profiles=False),
                             _adapter_for_source=lambda source: None)
    monkeypatch.setattr(seam, "gateway_runner", lambda: runner)
    monkeypatch.setattr(seam, "host_owner_subject", lambda: SOLVER)
    monkeypatch.setattr(seam, "_READY", {})
    monkeypatch.setattr(admission, "_INSTALLED", {})
    ctx = _Doors()
    try:
        loop.run_until_complete(asyncio.sleep(0))
        yield SimpleNamespace(module=module, admission=admission, store_module=store_module,
                              loop=loop, runner=runner, authorities=authorities, ctx=ctx,
                              real_ctx=_real_ctx(tmp_path), home=tmp_path, seam=seam)
    finally:
        pending = [task for task in asyncio.all_tasks(loop) if not task.done()]
        for task in pending:
            task.cancel()
        if pending:
            loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
        loop.close()


def _prepare_batch(store_module, home, session_id, press_id, *, secret_env=None):
    record = store_module.SessionQuestionStore(home=home)
    items = [{"question": "Which?", "choices": None}]
    if secret_env:
        items.append({"question": f"Provide {secret_env}?", "choices": None, "secret_kind": "secret_env",
                      "secret_facts": {"name": secret_env}})
    ids = [item["id"] for item in record.register_many(session_id, items)]
    record.save_draft(ids[0], "a")
    if secret_env:
        record.stage_receipt(ids[1], {"name": secret_env})
    assert record.commit_batch(press_id, session_id, ids, "frozen", "digest")[1] is True
    return record


def test_cold_start_install_waits_for_the_authority_then_attaches_the_load_walk(cold_start, monkeypatch):
    admission = cold_start.admission
    record = _prepare_batch(cold_start.store_module, cold_start.home, "s", "press-cold",
                            secret_env="DEPLOY_KEY")
    from terminal_backends import env_passthrough
    calls = []
    monkeypatch.setattr(env_passthrough, "register_env_passthrough",
                        lambda names: (calls.append(list(names)), [])[1])

    # Discovery time: register() runs before any runner authority exists; nothing is opened.
    ctx = cold_start.real_ctx
    before = _tree(cold_start.home)
    assert admission.install(ctx) is False
    assert _tree(cold_start.home) == before, "register() must not open the store before an authority exists"
    persistence = storage_handle(cold_start.home)
    seed_session(persistence, "s", "test")

    # The launch authority is built through the production initializer and published with no
    # intervening yield, so its ``call_soon(notify_authority_ready)`` runs after the publish.
    async def boot():
        from gateway.session_authority import initialize_session_authority

        authority = await initialize_session_authority(
            cold_start.runner, profile_id=str(cold_start.home), instance_id="boot",
            persistence=persistence, register=True)
        authority.sessions["s"] = LiveSession(SimpleNamespace(platform=None, user_id=SOLVER), "route")
        monkeypatch.setattr(authority, "_schedule", lambda ref: None)
        cold_start.authorities.add(cold_start.home, authority)
        return authority

    authority = cold_start.loop.run_until_complete(boot())
    _flush(cold_start.loop)
    assert calls, "the ready hook attached the profile's store"
    assert record.get_batch("press-cold")["state"] == "accepted", "the load walk retried the batch"
    assert "DEPLOY_KEY" in calls[0], "the load walk re-registered staged env NAMEs"
    rows = persistence.admissions.list(session_id="s", pending_only=False)
    assert [row.request_id for row in rows] == ["press-cold"]
    assert rows[0].status == "queued"

    calls.clear()
    # A second install() and a second notify for the same authority attach nothing twice.
    assert admission.install(ctx) is True
    cold_start.seam.notify_authority_ready(authority)
    _flush(cold_start.loop)
    assert calls == [], "a second attach must not re-register the staged names"
    assert len(persistence.admissions.list(session_id="s", pending_only=False)) == 1


def test_a_secondary_profile_authority_attaches_when_its_home_is_the_plugin_home(cold_start, monkeypatch):
    home = cold_start.home / "profiles" / "work"
    home.mkdir(parents=True)
    record = _prepare_batch(cold_start.store_module, home, "s2", "press-secondary")

    # The plugin loads under the secondary profile's home (a hot-served profile).
    import os

    os.environ["HERMES_HOME"] = str(home)
    try:
        assert cold_start.admission.install(cold_start.ctx) is False
        cold_start.loop.run_until_complete(_initialize(cold_start, "s2", source="work"))
        _flush(cold_start.loop)
    finally:
        os.environ["HERMES_HOME"] = str(cold_start.home)
    assert cold_start.ctx.admits == ["press-secondary"]
    assert record.get_batch("press-secondary")["state"] == "accepted"


async def _initialize(cold, session_id, *, source="test", live=True):
    """Publish an authority the way the runtime does, from inside the loop (so ``loop`` is set)."""
    authority = _make_authority(cold, session_id, source=source, live=live)
    cold.authorities.add(_home_for(cold, source), authority, name=None if source == "test" else source)
    # As ``initialize_session_authority`` does: call_soon, so the notify runs after the publish.
    notified = asyncio.Event()

    def _notify_and_mark():
        cold.seam.notify_authority_ready(authority)
        notified.set()

    cold.loop.call_soon(_notify_and_mark)
    await notified.wait()
    return authority


def _home_for(cold, source):
    return cold.home if source == "test" else cold.home / "profiles" / source


def _make_authority(cold, session_id, *, source="test", live=True):
    from gateway.session_authority import LiveSession, SessionAuthority

    home = _home_for(cold, source)
    home.mkdir(parents=True, exist_ok=True)
    persistence = storage_handle(home)
    seed_session(persistence, session_id, source)
    epoch = persistence.runtime.begin_epoch(instance_id=source)
    authority = SessionAuthority(cold.runner, profile_id=str(home), instance_id=source, epoch=epoch,
                                 persistence=persistence)
    if live:
        authority.sessions[session_id] = LiveSession(SimpleNamespace(platform=None, user_id=SOLVER), "route")
    return authority


def test_a_commit_schedules_the_walk_and_a_refusal_schedules_nothing(cold_start, monkeypatch):
    admission = cold_start.admission
    record = cold_start.store_module.SessionQuestionStore(home=cold_start.home)
    ids = [item["id"] for item in record.register_many("s", [{"question": "Which?", "choices": None}])]
    record.save_draft(ids[0], "the short path")
    authority = _make_authority(cold_start, "s")
    monkeypatch.setattr(authority, "_schedule", lambda ref: None)
    ctx = cold_start.real_ctx

    async def scenario():
        cold_start.authorities.add(cold_start.home, authority)
        assert admission.install(ctx) is True
        await asyncio.sleep(0)  # let the load walk settle

        committed = admission.submit_batch(record, "s", "press-auto", {
            "question_ids": ids, "answers": {ids[0]: "the short path"}})
        assert committed["ok"] is True and committed["created"] is True
        # No manual walk: the commit's scheduling must advance the batch on the running loop.
        for _ in range(20):
            await asyncio.sleep(0)
            if record.get_batch("press-auto")["state"] == "accepted":
                break
        else:
            raise AssertionError("the commit scheduled no walk that admitted the batch")
        rows = authority.persistence.admissions.list(session_id="s", pending_only=False)
        assert [row.request_id for row in rows] == ["press-auto"]
        assert rows[0].status == "queued"

        replay = admission.submit_batch(record, "s", "press-auto", {
            "question_ids": ids, "answers": {ids[0]: "the short path"}})
        assert replay["created"] is False
        other = [item["id"] for item in record.register_many("s", [{"question": "Other?", "choices": None}])]
        refused = admission.submit_batch(record, "s", "press-refused", {
            "question_ids": other, "answers": {}})
        assert refused["ok"] is False and refused["error"] == "nothing_sent"
        unknown = await ctx.resolve_owner_batch_unknown("s", "press-missing")
        assert unknown == {"ok": False, "reason": "not_found"}
        await asyncio.sleep(0)
        assert len(authority.persistence.admissions.list(session_id="s", pending_only=False)) == 1

    cold_start.loop.run_until_complete(scenario())


def test_reload_rebinds_capacity_notify_and_drains_the_committed_batch(cold_start, monkeypatch):
    from hermes_constants import hermes_home_key

    admission = cold_start.admission
    record = _prepare_batch(cold_start.store_module, cold_start.home, "s", "press-reload")
    authority = _make_authority(cold_start, "s")
    monkeypatch.setattr(authority, "_schedule", lambda ref: None)
    key = hermes_home_key(cold_start.home)
    real_schedule = admission._schedule
    loads = []

    def tracked_schedule(ctx, store, session_id, profile_home, *, load=False):
        if load:
            loads.append(ctx)
        return real_schedule(ctx, store, session_id, profile_home, load=load)

    monkeypatch.setattr(admission, "_schedule", tracked_schedule)
    ctx1, manager1 = _tracked_ctx(cold_start.home)

    async def scenario():
        cold_start.authorities.add(cold_start.home, authority)
        actor = SessionActor(SOLVER, authority.profile_id, frozenset({"session:submit"}), "cli")
        ref = SessionRef(authority.profile_id, "s")
        for index in range(ADMISSION_QUEUE_MAX):
            await authority.submit(actor, Submission(request_id=f"fill-{index}", ref=ref,
                                                      payload={"text": "fill"}, intent="queue"))

        assert admission.install(ctx1) is True
        await _settle_task_work()
        assert authority.capacity_notify is not None
        assert record.get_batch("press-reload")["native_status"] == "queue_full"
        assert record.get_batch("press-reload")["state"] == "committed"

        # ``reload-plugins``: the manager disposes every ctx1 registration in reverse order.
        manager1.unload()
        assert authority.capacity_notify is None
        assert key not in cold_start.seam._READY, "the unloaded ctx's ready hook is gone"
        assert admission.installed_context(record) is None

        loads.clear()
        ctx2, _manager2 = _tracked_ctx(cold_start.home)
        assert admission.install(ctx2) is True
        await _settle_task_work()
        assert authority.capacity_notify is not None
        entry = admission.installed_context(record)
        assert entry is not None and entry[0] is ctx2
        assert authority.owner_batch_attached[key] is ctx2
        assert loads == [ctx2], "the reload attaches once and runs one load walk"
        assert admission.install(ctx2) is True
        cold_start.seam.notify_authority_ready(authority)
        await _settle_task_work()
        assert loads == [ctx2], "a second install and notify must not attach twice"

        head = authority.persistence.admissions.list(session_id="s", pending_only=True)[0]
        await authority.cancel_queued(
            SessionActor(SOLVER, authority.profile_id,
                         frozenset({"session:submit", "session:control"}), "cli"),
            ref, head.admission_id)
        await _settle_task_work()
        assert record.get_batch("press-reload")["state"] == "accepted"
        row = authority.persistence.admissions.find(
            principal_id=SOLVER, session_id="s", request_id="press-reload")
        assert row is not None and row.status == "queued"

    cold_start.loop.run_until_complete(scenario())


def test_an_unscoped_lookup_never_borrows_another_profiles_authority(cold_start, monkeypatch):
    from gateway import session_owner_batch as seam

    launch = cold_start.loop.run_until_complete(_initialize(cold_start, "s"))
    secondary = cold_start.loop.run_until_complete(
        _initialize(cold_start, "idle-on-secondary", source="work", live=False))
    assert seam.authority_for("idle-on-secondary") is None
    assert seam.authority_for("s") is launch
    refused = cold_start.loop.run_until_complete(seam.admit_owner_batch(
        "idle-on-secondary", "press-unscoped", "text", profile_home=None))
    assert refused == {"ok": False, "reason": "no_authority"}
    assert secondary.persistence.admissions.find(
        principal_id=SOLVER, session_id="idle-on-secondary", request_id="press-unscoped") is None
    assert launch.persistence.admissions.find(
        principal_id=SOLVER, session_id="idle-on-secondary", request_id="press-unscoped") is None


@pytest.mark.asyncio
@pytest.mark.parametrize("delivered", [True, False])
async def test_a_delivered_steer_notifies_capacity_and_a_revert_does_not(tmp_path, monkeypatch, delivered):
    from gateway import session_queued_controls
    from gateway.session_controls import AuthorityConnection
    from tests.fixtures.storage_holder import raw_holder

    db, authority, persistence = _authority(tmp_path, monkeypatch)
    raw_holder(persistence)._execute_write(lambda conn: conn.execute(
        "UPDATE sessions SET source='gui' WHERE id=?", (SESSION,)))
    monkeypatch.setattr(session_queued_controls, "_deliver", lambda *args, **kwargs: (delivered, delivered))
    monkeypatch.setattr(authority, "_schedule", lambda ref: None)
    seen = []
    registered = authority.register_capacity_notify(seen.append)
    connection = AuthorityConnection(authority, object(), {"user_id": SOLVER})
    connection.subscriptions[SESSION] = "attached"
    agent = SimpleNamespace(steer=lambda text, ticket=None: True)
    try:
        with db:
            for request_id in ("running", "follow-up"):
                persistence.admissions.admit(epoch=authority.epoch, principal_id=SOLVER,
                                             session_id=SESSION, request_id=request_id,
                                             payload={"text": request_id})
            running = persistence.admissions.claim(epoch=authority.epoch, session_id=SESSION)
            assert running.request_id == "running"
            follow = persistence.admissions.find(principal_id=SOLVER, session_id=SESSION,
                                                 request_id="follow-up")
            authority.adopted[SESSION] = (running.generation, agent)
            authority.executing[SESSION] = running.generation
            session_queued_controls._register(authority, SESSION, running.generation,
                                              follow.admission_id)
            seen.clear()
            reply = await connection.dispatch({"id": 1, "method": "prompt.steer_queued", "params": {
                "session_id": SESSION, "admission_id": follow.admission_id}})
            if delivered:
                assert "error" not in reply, reply
                assert seen == [SESSION]
            else:
                assert reply["error"]["data"]["reason"] == "steer_unavailable", reply
                assert seen == [], "a reverted steer keeps its queue place: no slot freed"
    finally:
        registered()


@pytest.mark.asyncio
async def test_admit_owner_batch_steers_into_running_turn_and_settles_steered(tmp_path, monkeypatch):
    db, authority, _persistence = _authority(tmp_path, monkeypatch)
    monkeypatch.setattr(authority, "_schedule",
                        lambda ref: SessionAuthority._schedule(authority, ref))
    claimed, release = asyncio.Event(), asyncio.Event()
    ran, steered_texts = [], []

    class _Agent:
        def __init__(self):
            self.parts = []
            self.consumed = set()

        def steer(self, text, *, ticket=None):
            self.parts.append((ticket, text))
            return True

        def drain_steers(self):
            out = [text for _, text in self.parts]
            for ticket, _ in self.parts:
                self.consumed.add(ticket)
            self.parts.clear()
            return out

        def withdraw_steer(self, ticket):
            if ticket in self.consumed:
                return False
            before = len(self.parts)
            self.parts = [part for part in self.parts if part[0] != ticket]
            return len(self.parts) != before

        def clear_interrupt(self, *args, **kwargs):
            pass

    agent = _Agent()

    async def execute(_authority, ref, row):
        ran.append(row["request_id"])
        _authority.adopt_agent(ref.session_id, row["generation"], agent)
        claimed.set()
        await asyncio.wait_for(release.wait(), 10)
        steered_texts.extend(agent.drain_steers())
        return "done"

    monkeypatch.setattr(session_finite, "execute_finite_admission", execute)
    with db:
        await _submit(authority, "running-turn")
        await asyncio.wait_for(claimed.wait(), 10)

        answer_text = "Session questions (1 answered):\n- q1 Which path?: short"
        admitted = await seam.admit_owner_batch(SESSION, "press-steer", answer_text,
                                                profile_home=str(tmp_path))
        assert admitted["ok"] is True
        assert (admitted["receipt"]["status"], admitted["receipt"]["outcome"]) == ("terminal", "steering")
        assert len(agent.parts) == 1 and agent.parts[0][1] == answer_text

        # Replaying the same request_id while steering does not deliver twice.
        replay = await seam.admit_owner_batch(SESSION, "press-steer", answer_text,
                                              profile_home=str(tmp_path))
        assert replay["ok"] is True
        assert (replay["receipt"]["status"], replay["receipt"]["outcome"]) == ("terminal", "steering")
        assert len(agent.parts) == 1

        release.set()
        await asyncio.wait_for(authority.sessions[SESSION].task, 10)
        assert ran == ["running-turn"], "steered answer must not also run as a queued turn"
        assert steered_texts == [answer_text]
        info = seam.admission_record(SESSION, "press-steer", profile_home=str(tmp_path))
        assert info is not None
        assert (info["status"], info["outcome"]) == ("terminal", "steered")


@pytest.mark.asyncio
async def test_admit_owner_batch_falls_back_to_queue_when_unconsumed_or_unsteerable(tmp_path, monkeypatch):
    db, authority, _persistence = _authority(tmp_path, monkeypatch)
    monkeypatch.setattr(authority, "_schedule",
                        lambda ref: SessionAuthority._schedule(authority, ref))
    claimed, release = asyncio.Event(), asyncio.Event()
    ran = []

    class _UnconsumingAgent:
        def __init__(self):
            self.parts = []

        def steer(self, text, *, ticket=None):
            self.parts.append((ticket, text))
            return True

        def withdraw_steer(self, ticket):
            before = len(self.parts)
            self.parts = [part for part in self.parts if part[0] != ticket]
            return len(self.parts) != before

        def clear_interrupt(self, *args, **kwargs):
            pass

    agent = _UnconsumingAgent()

    async def execute(_authority, ref, row):
        ran.append(row["request_id"])
        if row["request_id"] == "running-turn":
            _authority.adopt_agent(ref.session_id, row["generation"], agent)
            claimed.set()
            await asyncio.wait_for(release.wait(), 10)
        return "done"

    monkeypatch.setattr(session_finite, "execute_finite_admission", execute)
    with db:
        await _submit(authority, "running-turn")
        await asyncio.wait_for(claimed.wait(), 10)

        admitted = await seam.admit_owner_batch(SESSION, "press-requeue", "Session questions (1 answered):\n- q1 a",
                                                profile_home=str(tmp_path))
        assert admitted["ok"] is True
        assert (admitted["receipt"]["status"], admitted["receipt"]["outcome"]) == ("terminal", "steering")

        # Running turn finishes without draining the steer: settlement requeues it and drain runs it.
        release.set()
        await asyncio.wait_for(authority.sessions[SESSION].task, 10)
        assert ran == ["running-turn", "press-requeue"]
        info = seam.admission_record(SESSION, "press-requeue", profile_home=str(tmp_path))
        assert info is not None
        assert (info["status"], info["outcome"]) == ("terminal", "completed")


@pytest.mark.asyncio
async def test_admit_owner_batch_stays_queued_when_no_agent_adopted_yet(tmp_path, monkeypatch):
    db, authority, persistence = _authority(tmp_path, monkeypatch)
    with db:
        persistence.admissions.admit(epoch=authority.epoch, principal_id=SOLVER,
                                     session_id=SESSION, request_id="running-no-agent",
                                     payload={"text": "running"})
        running = persistence.admissions.claim(epoch=authority.epoch, session_id=SESSION)
        authority.executing[SESSION] = running.generation
        # No adopted agent yet: must leave the batch queued instead of failing.
        admitted = await seam.admit_owner_batch(SESSION, "press-queued", "Session questions (1 answered):\n- q1 a",
                                                profile_home=str(tmp_path))
        assert admitted["ok"] is True
        assert admitted["receipt"]["status"] == "queued"
        row = _row(persistence, "press-queued")
        assert row is not None and row["status"] == "queued"


def test_gateway_runner_never_imports_the_gateway_module(monkeypatch):
    """A plugin load runs on the discovery worker while the launching thread may still be inside
    ``gateway.run``'s import, which reaches the plugin manager. Importing that module from the
    worker waits on the lock the launching thread holds while it joins the load: the whole load
    stalls into the per-plugin deadline and the plugin's tools never reach a session."""
    import sys

    monkeypatch.setitem(sys.modules, "gateway.run", None)

    assert seam.gateway_runner() is None
