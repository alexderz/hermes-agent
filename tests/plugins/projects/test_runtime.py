"""N8: an injected test runtime is not replaced by runtime_for_context."""

from __future__ import annotations

from types import SimpleNamespace

from plugins.projects import runtime
from plugins.projects.service import ProjectService


def test_set_runtime_persists_across_runtime_for_context(tmp_path):
    data_dir = tmp_path / "profile" / "plugin-data" / "projects"
    service = ProjectService(data_dir, profile_home=tmp_path / "profile")
    services = SimpleNamespace(data_dir=data_dir, profile_home=tmp_path / "profile")
    ctx = SimpleNamespace(services=services)
    runtime.set_runtime(data_dir, service)
    try:
        resolved = runtime.runtime_for_context(ctx)
        assert resolved is service
    finally:
        runtime.forget_runtime(data_dir)
    fresh = runtime.runtime_for_context(ctx)
    assert fresh is not service
