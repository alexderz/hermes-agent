"""Role defaults come live from model-policy.yaml; explicit pins always win."""

from __future__ import annotations

import threading

from hermes_plugins.session_roles import specialist
from hermes_plugins.session_roles.specialist import create_tagged_session
from hermes_plugins.session_roles.store import assignment_map, write_role_file

POLICY = """\
version: 1
roles:
  reviewer:
    provider: hermes-agy
    model: gemini-4-neon
    pool: agy-gemini
pools:
  agy-gemini:
    status: normal
    substitute:
      provider: hermes-agy
      model: claude-opus-5-5
"""


def write_policy(home, text=POLICY):
    (home / "model-policy.yaml").write_text(text, encoding="utf-8")


def capture_session():
    seen = {}

    def session_create(payload):
        seen.update(payload)
        return {"session_id": "spec-policy"}

    return seen, session_create


def test_omitted_model_and_provider_use_the_live_policy(db, hermes_home):
    write_role_file("reviewer", "Review the diff.")
    write_policy(hermes_home)
    seen, session_create = capture_session()

    result = create_tagged_session("reviewer", "Review", session_create=session_create)

    assert result["ok"] is True
    assert seen["provider"] == "hermes-agy"
    assert seen["model"] == "gemini-4-neon"


def test_explicit_pins_win_even_when_the_pool_is_paused(db, hermes_home):
    write_role_file("reviewer", "Review the diff.")
    write_policy(hermes_home, POLICY.replace("    status: normal", "    status: pause"))
    seen, session_create = capture_session()

    result = create_tagged_session(
        "reviewer", "Review", model="explicit-model", provider="explicit-provider",
        session_create=session_create,
    )

    assert result["ok"] is True
    assert seen["model"] == "explicit-model"
    assert seen["provider"] == "explicit-provider"


def test_an_explicit_model_alone_does_not_get_a_policy_provider(db, hermes_home):
    write_role_file("reviewer", "Review the diff.")
    write_policy(hermes_home)
    seen, session_create = capture_session()

    result = create_tagged_session("reviewer", "Review", model="explicit-model",
                                   session_create=session_create)

    assert result["ok"] is True
    assert seen["model"] == "explicit-model"
    assert "provider" not in seen


def test_a_paused_pool_holds_instead_of_downgrading(db, hermes_home):
    write_role_file("reviewer", "Review the diff.")
    write_policy(hermes_home, POLICY.replace("    status: normal", "    status: pause"))
    seen, session_create = capture_session()

    result = create_tagged_session("reviewer", "Review", session_create=session_create)

    assert result["ok"] is False
    assert result["error"].startswith("pool_paused: ")
    assert "paused" in result["error"]
    assert seen == {}
    assert assignment_map() == {}


def test_a_substitute_pool_routes_to_its_backup(db, hermes_home):
    write_role_file("reviewer", "Review the diff.")
    write_policy(hermes_home, POLICY.replace("    status: normal", "    status: substitute"))
    seen, session_create = capture_session()

    result = create_tagged_session("reviewer", "Review", session_create=session_create)

    assert result["ok"] is True
    assert seen["provider"] == "hermes-agy"
    assert seen["model"] == "claude-opus-5-5"


def test_a_manual_only_pool_holds(db, hermes_home):
    write_role_file("reviewer", "Review the diff.")
    write_policy(hermes_home, POLICY.replace("    status: normal", "    status: manual_only"))
    seen, session_create = capture_session()

    result = create_tagged_session("reviewer", "Review", session_create=session_create)

    assert result["ok"] is False
    assert result["error"].startswith("pool_paused: ")
    assert "manual-only" in result["error"]
    assert seen == {}


def test_an_absent_policy_leaves_the_existing_behaviour(db, hermes_home):
    write_role_file("reviewer", "Review the diff.")
    seen, session_create = capture_session()

    result = create_tagged_session("reviewer", "Review", session_create=session_create)

    assert result["ok"] is True
    assert "model" not in seen
    assert "provider" not in seen


def test_a_role_missing_from_the_policy_keeps_the_existing_behaviour(db, hermes_home):
    write_role_file("worker", "Do the work.")
    write_policy(hermes_home)
    seen, session_create = capture_session()

    result = create_tagged_session("worker", "Work", session_create=session_create)

    assert result["ok"] is True
    assert "model" not in seen
    assert "provider" not in seen


def test_concurrent_first_load_never_returns_a_half_initialised_cache(monkeypatch):
    monkeypatch.setattr(specialist, "_POLICY_MODULE_TRIED", False)
    monkeypatch.setattr(specialist, "_POLICY_MODULE", None)
    results = []
    lock = threading.Lock()
    barrier = threading.Barrier(8)

    def load():
        barrier.wait()
        module = specialist._model_policy_module()
        with lock:
            results.append(module)

    threads = [threading.Thread(target=load) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert len(results) == 8
    assert results[0] is not None
    assert all(module is results[0] for module in results)
