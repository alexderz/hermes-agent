"""Three-tier skill governance: classification, guards, git persistence, review short-circuit,
and curator Tier 1/2 immunity."""

from __future__ import annotations

import json
import os
import subprocess
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _clear_caches() -> None:
    from agent import skill_utils
    skill_utils._external_dirs_cache_clear()
    try:
        from hermes_cli import config as cfg
        cfg._LOAD_CONFIG_CACHE.clear()
        cfg._RAW_CONFIG_CACHE.clear()
    except Exception:
        pass


def _write_config(home: Path, text: str) -> Path:
    home.mkdir(parents=True, exist_ok=True)
    path = home / "config.yaml"
    path.write_text(text, encoding="utf-8")
    _clear_caches()
    return path


def _make_project(primary: Path, *, slug: str = "demo", name: str = "Demo Project",
                  folders: list[Path] | None = None, archive: bool = False) -> str:
    from hermes_cli import projects_db
    conn = projects_db.connect()
    try:
        pid = projects_db.create_project(
            conn, name=name, slug=slug, primary_path=str(primary),
            folders=[str(f) for f in (folders or [primary])],
        )
        if archive:
            projects_db.archive_project(conn, pid)
        return pid
    finally:
        conn.close()


def _write_skill(skill_dir: Path, name: str, *, managed_by: str | None = "hermes",
                 owner: str | None = "demo", body: str = "\n# Skill\n\nStep 1: do the thing.\n") -> Path:
    skill_dir.mkdir(parents=True, exist_ok=True)
    lines = ["---", f"name: {name}", f"description: Test skill {name}."]
    if managed_by is not None or owner is not None:
        lines.append("metadata:")
        lines.append("  hermes:")
        if managed_by is not None:
            lines.append(f"    managed_by: {managed_by}")
        if owner is not None:
            lines.append(f"    owner_project: {owner}")
    lines.append("---")
    (skill_dir / "SKILL.md").write_text("\n".join(lines) + body, encoding="utf-8")
    return skill_dir


@contextmanager
def _review_origin(*, attended: bool = False):
    from tools.skill_provenance import (
        BACKGROUND_REVIEW, reset_current_write_origin, reset_review_attended,
        set_current_write_origin, set_review_attended,
    )
    origin_token = set_current_write_origin(BACKGROUND_REVIEW)
    attended_token = set_review_attended(attended)
    try:
        yield
    finally:
        reset_review_attended(attended_token)
        reset_current_write_origin(origin_token)


@pytest.fixture
def gov_env(tmp_path, monkeypatch):
    home = tmp_path / "home"
    local_skills = home / "skills"
    local_skills.mkdir(parents=True)
    proj = tmp_path / "proj"
    proj.mkdir()
    proj_skills = proj / ".hermes" / "skills"
    proj_skills.mkdir(parents=True)
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.delenv("TERMINAL_CWD", raising=False)
    _write_config(home, "skills:\n  external_dirs: []\n  project_discovery: true\n")
    monkeypatch.chdir(proj)
    _clear_caches()
    yield SimpleNamespace(
        tmp_path=tmp_path, home=home, local_skills=local_skills,
        proj=proj, proj_skills=proj_skills, config=home / "config.yaml",
    )
    _clear_caches()


def _write_usage(home: Path, data: dict) -> None:
    (home / "skills" / ".usage.json").write_text(json.dumps(data), encoding="utf-8")


# ---------------------------------------------------------------------------
# Tier classification matrix
# ---------------------------------------------------------------------------


class TestTierClassification:
    def test_tier3_active_project_hermes_created_skill(self, gov_env):
        _make_project(gov_env.proj)
        skill = _write_skill(gov_env.proj_skills / "tier3-skill", "tier3-skill")
        from tools import skill_tier
        active = skill_tier.resolve_active_project()
        assert active is not None and active.slug == "demo"
        ok, _reason = skill_tier.is_tier3_project_skill("tier3-skill", skill, active_project=active)
        assert ok is True
        assert skill_tier.classify_skill_tier("tier3-skill", skill, active_project=active)[0] == skill_tier.TIER_3_PROJECT

    def test_tier1_bundled_hub_essential_protected(self, gov_env, monkeypatch):
        _make_project(gov_env.proj)
        from tools import skill_usage, skill_tier
        _write_skill(gov_env.proj_skills / "bundled-skill", "bundled-skill")
        (gov_env.local_skills / ".bundled_manifest").write_text("bundled-skill:abc\n", encoding="utf-8")
        _write_skill(gov_env.proj_skills / "hub-skill", "hub-skill")
        hub = gov_env.local_skills / ".hub"
        hub.mkdir(parents=True, exist_ok=True)
        (hub / "lock.json").write_text(
            json.dumps({"version": 1, "installed": {"hub-skill": {"install_path": ""}}}), encoding="utf-8")
        _write_skill(gov_env.proj_skills / "hermes-agent", "hermes-agent")
        _write_skill(gov_env.proj_skills / "protected-builtin", "protected-builtin")
        monkeypatch.setattr(skill_usage, "PROTECTED_BUILTIN_SKILLS", {"protected-builtin"})

        for name in ("bundled-skill", "hub-skill", "hermes-agent", "protected-builtin"):
            skill = gov_env.proj_skills / name
            ok, _reason = skill_tier.is_tier3_project_skill(name, skill)
            assert ok is False, name
            tier, _ = skill_tier.classify_skill_tier(name, skill)
            assert tier == skill_tier.TIER_1_IMMUTABLE, (name, tier)

    def test_tier1_manual_third_party_fails_closed(self, gov_env):
        _make_project(gov_env.proj)
        from tools import skill_tier
        skill = _write_skill(gov_env.proj_skills / "manual-3p", "manual-3p", managed_by=None, owner=None)
        ok, reason = skill_tier.is_tier3_project_skill("manual-3p", skill)
        assert ok is False and "provenance" in reason
        tier, _ = skill_tier.classify_skill_tier("manual-3p", skill)
        assert tier == skill_tier.TIER_1_IMMUTABLE

    def test_tier1_agents_skills_convention(self, gov_env):
        _make_project(gov_env.proj)
        from tools import skill_tier
        skill = _write_skill(gov_env.proj / ".agents" / "skills" / "conv-skill", "conv-skill")
        ok, _ = skill_tier.is_tier3_project_skill("conv-skill", skill)
        assert ok is False
        tier, reason = skill_tier.classify_skill_tier("conv-skill", skill)
        assert tier == skill_tier.TIER_1_IMMUTABLE and ".agents" in reason

    def test_tier2_external_dirs_plain_and_readonly(self, gov_env, tmp_path):
        ext_plain = tmp_path / "ext-plain"
        ext_ro = tmp_path / "ext-ro"
        plain_skill = _write_skill(ext_plain / "ext-plain-skill", "ext-plain-skill")
        ro_skill = _write_skill(ext_ro / "ext-ro-skill", "ext-ro-skill")
        _write_config(gov_env.home, (
            "skills:\n  project_discovery: true\n  external_dirs:\n"
            f"    - {ext_plain}\n"
            f"    - path: {ext_ro}\n      read_only: true\n"
        ))
        from agent import skill_utils
        from tools import skill_tier
        assert ext_plain.resolve() in skill_utils.get_external_skills_dirs()
        assert ext_ro.resolve() in skill_utils.get_external_skills_dirs()
        assert skill_utils.get_readonly_external_skills_dirs() == [ext_ro.resolve()]
        assert skill_utils.is_readonly_external_skill_path(ro_skill) is True
        assert skill_utils.is_readonly_external_skill_path(plain_skill) is False
        assert skill_utils.is_configured_external_dir_path(plain_skill) is True
        assert skill_tier.classify_skill_tier("ext-plain-skill", plain_skill)[0] == skill_tier.TIER_2_SHARED
        assert skill_tier.classify_skill_tier("ext-ro-skill", ro_skill)[0] == skill_tier.TIER_2_SHARED
        assert skill_tier.is_tier3_project_skill("ext-ro-skill", ro_skill)[0] is False

    def test_tier2_global_other_project_pinned_locked(self, gov_env, tmp_path):
        _make_project(gov_env.proj)
        from tools import skill_tier
        global_skill = _write_skill(gov_env.local_skills / "global-skill", "global-skill")
        assert skill_tier.classify_skill_tier("global-skill", global_skill)[0] == skill_tier.TIER_2_SHARED

        other_primary = tmp_path / "other-proj"
        other_primary.mkdir()
        _make_project(other_primary, slug="other", name="Other Project")
        other_skill = _write_skill(other_primary / ".hermes" / "skills" / "other-skill", "other-skill", owner="other")
        ok, _ = skill_tier.is_tier3_project_skill("other-skill", other_skill)
        assert ok is False

        # Cross-project hijack: located in the active project tree but owned by another project.
        hijack = _write_skill(gov_env.proj_skills / "hijack", "hijack", owner="other")
        ok, reason = skill_tier.is_tier3_project_skill("hijack", hijack)
        assert ok is False and "another project" in reason
        assert skill_tier.classify_skill_tier("hijack", hijack)[0] == skill_tier.TIER_2_SHARED

        pinned = _write_skill(gov_env.proj_skills / "pinned-skill", "pinned-skill")
        locked = _write_skill(gov_env.proj_skills / "locked-skill", "locked-skill")
        _write_usage(gov_env.home, {
            "pinned-skill": {"pinned": True, "locked": False},
            "locked-skill": {"pinned": False, "locked": True},
        })
        for name, skill in (("pinned-skill", pinned), ("locked-skill", locked)):
            ok, reason = skill_tier.is_tier3_project_skill(name, skill)
            assert ok is False and ("pinned" in reason or "locked" in reason), reason
            assert skill_tier.classify_skill_tier(name, skill)[0] == skill_tier.TIER_2_SHARED

    def test_unreadable_usage_sidecar_and_symlink_escape_fail_closed(self, gov_env, tmp_path):
        _make_project(gov_env.proj)
        from tools import skill_tier
        skill = _write_skill(gov_env.proj_skills / "sidecar-skill", "sidecar-skill")
        (gov_env.local_skills / ".usage.json").write_text("{not json", encoding="utf-8")
        ok, reason = skill_tier.is_tier3_project_skill("sidecar-skill", skill)
        assert ok is False and "usage sidecar unreadable" in reason

        # Symlinked skill directory inside the project tree fails closed.
        outside = tmp_path / "outside-skill"
        _write_skill(outside, "linked-skill")
        link = gov_env.proj_skills / "linked-skill"
        link.symlink_to(outside, target_is_directory=True)
        ok, reason = skill_tier.is_tier3_project_skill("linked-skill", link)
        assert ok is False and "symlink" in reason


# ---------------------------------------------------------------------------
# Active-project resolution and project skill discovery
# ---------------------------------------------------------------------------


class TestProjectResolution:
    def test_projects_db_primary_and_secondary_folder_resolution(self, gov_env, tmp_path, monkeypatch):
        from tools import skill_tier
        # Read-only lookup must not create the DB when absent.
        assert skill_tier.resolve_active_project(gov_env.proj) is None
        assert not (gov_env.home / "projects.db").exists()

        secondary = tmp_path / "secondary"
        secondary.mkdir()
        _make_project(gov_env.proj, folders=[gov_env.proj, secondary])
        assert (gov_env.home / "projects.db").exists()
        active = skill_tier.resolve_active_project(gov_env.proj)
        assert active is not None
        assert active.id and active.slug == "demo" and active.name == "Demo Project"
        assert active.primary_path == gov_env.proj.resolve()
        assert active.skills_dir == (gov_env.proj / ".hermes" / "skills").resolve()

        # A session inside a secondary folder resolves the project's primary skills dir.
        monkeypatch.chdir(secondary)
        from_secondary = skill_tier.resolve_active_project()
        assert from_secondary is not None
        assert from_secondary.primary_path == gov_env.proj.resolve()

        # Tier 3 skill under the primary vault is usable from the secondary folder.
        skill = _write_skill(gov_env.proj_skills / "vault-skill", "vault-skill")
        ok, _ = skill_tier.is_tier3_project_skill("vault-skill", skill)
        assert ok is True
        names = [entry["name"] for entry in skill_tier.list_active_project_tier3_skills()]
        assert "vault-skill" in names

    def test_archived_project_is_not_resolved(self, gov_env):
        from tools import skill_tier
        _make_project(gov_env.proj, archive=True)
        assert skill_tier.resolve_active_project(gov_env.proj) is None

    def test_project_skills_dirs_order_and_trusted_fallback(self, gov_env, tmp_path, monkeypatch):
        from agent import skill_utils
        from tools import skill_tier
        trusted = tmp_path / "trusted"
        (trusted / ".git").mkdir(parents=True)
        (trusted / ".hermes" / "skills").mkdir(parents=True)
        (trusted / ".agents" / "skills").mkdir(parents=True)
        secondary = trusted
        _make_project(gov_env.proj, folders=[gov_env.proj, secondary])
        _write_config(gov_env.home, (
            "skills:\n  project_discovery: true\n"
            f"  trusted_project_dirs: ['{trusted}']\n"
        ))
        # Trusted fallback without projects.db match.
        fallback_repo = tmp_path / "fallback-repo"
        (fallback_repo / ".git").mkdir(parents=True)
        (fallback_repo / ".hermes" / "skills").mkdir(parents=True)
        _write_config(gov_env.home, (
            "skills:\n  project_discovery: true\n"
            f"  trusted_project_dirs: ['{fallback_repo}', '{trusted}']\n"
        ))
        monkeypatch.chdir(fallback_repo)
        active = skill_tier.resolve_active_project()
        assert active is not None and active.id is None
        assert active.slug == "fallback-repo" and active.primary_path == fallback_repo.resolve()
        assert active.skills_dir == (fallback_repo / ".hermes" / "skills").resolve()
        assert skill_utils.get_project_skills_dirs() == [(fallback_repo / ".hermes" / "skills").resolve()]

        monkeypatch.chdir(secondary)
        dirs = skill_utils.get_project_skills_dirs()
        assert dirs == [
            (gov_env.proj / ".hermes" / "skills").resolve(),
            (trusted / ".hermes" / "skills").resolve(),
            (trusted / ".agents" / "skills").resolve(),
        ]
        _write_config(gov_env.home, "skills:\n  project_discovery: false\n  trusted_project_dirs: ['"
                      f"{fallback_repo}']\n")
        assert skill_tier.resolve_active_project(fallback_repo) is None
        assert skill_utils.get_project_skills_dirs() == []


# ---------------------------------------------------------------------------
# Read-only external dirs and background-review tier guard matrix
# ---------------------------------------------------------------------------


class TestGovernanceGuards:
    def test_readonly_external_dir_refused_foreground_and_review(self, gov_env, tmp_path):
        ext_plain = tmp_path / "ext-plain"
        ext_ro = tmp_path / "ext-ro"
        plain_dir = _write_skill(ext_plain / "plain-skill", "plain-skill")
        ro_dir = _write_skill(ext_ro / "ro-skill", "ro-skill")
        _write_config(gov_env.home, (
            "skills:\n  project_discovery: true\n  external_dirs:\n"
            f"    - {ext_plain}\n"
            f"    - path: {ext_ro}\n      read_only: true\n"
        ))
        from tools.skill_manager_tool import skill_manage
        from tools.skill_manager_guards import mark_background_review_skill_read

        plain_patch = json.loads(skill_manage(
            action="patch", name="plain-skill", old_string="do the thing", new_string="do it better"))
        assert plain_patch["success"] is True, plain_patch

        before = (ro_dir / "SKILL.md").read_text(encoding="utf-8")
        for op in (
            dict(action="patch", old_string="do the thing", new_string="hacked"),
            dict(action="write_file", file_path="references/new.md", file_content="x"),
            dict(action="delete", absorbed_into=""),
        ):
            result = json.loads(skill_manage(name="ro-skill", **op))
            assert result["success"] is False and result.get("_read_only_tier") is True, result
        assert (ro_dir / "SKILL.md").read_text(encoding="utf-8") == before

        mark_background_review_skill_read(ro_dir / "SKILL.md")
        with _review_origin():
            bg = json.loads(skill_manage(
                action="patch", name="ro-skill", old_string="do the thing", new_string="bg hack"))
        assert bg["success"] is False and bg.get("_read_only_tier") is True, bg
        assert (ro_dir / "SKILL.md").read_text(encoding="utf-8") == before

        mark_background_review_skill_read(plain_dir / "SKILL.md")
        with _review_origin():
            bg_plain = json.loads(skill_manage(
                action="patch", name="plain-skill", old_string="do it better", new_string="bg hack"))
        assert bg_plain["success"] is False and bg_plain.get("_tier_blocked") is True, bg_plain

    def test_unattended_review_tier3_only_patch_write_remove(self, gov_env):
        _make_project(gov_env.proj)
        skill = _write_skill(gov_env.proj_skills / "tier3-skill", "tier3-skill")
        (skill / "references").mkdir()
        (skill / "references" / "old.md").write_text("old\n", encoding="utf-8")
        from tools.skill_manager_tool import skill_manage
        from tools.skill_manager_guards import mark_background_review_skill_read
        with _review_origin():
            mark_background_review_skill_read(skill / "SKILL.md")
            patch_res = json.loads(skill_manage(
                action="patch", name="tier3-skill", old_string="do the thing", new_string="do the improved thing"))
            write_res = json.loads(skill_manage(
                action="write_file", name="tier3-skill", file_path="references/new.md", file_content="new\n"))
            mark_background_review_skill_read(skill / "references" / "old.md")
            remove_res = json.loads(skill_manage(
                action="remove_file", name="tier3-skill", file_path="references/old.md"))
            create_res = json.loads(skill_manage(
                action="create", name="brand-new", content="---\nname: brand-new\ndescription: x\n---\nbody\n"))
            delete_res = json.loads(skill_manage(
                action="delete", name="tier3-skill", absorbed_into=""))
        assert patch_res["success"] is True, patch_res
        assert write_res["success"] is True, write_res
        assert remove_res["success"] is True, remove_res
        assert create_res["success"] is False and create_res.get("_tier_blocked") is True, create_res
        assert delete_res["success"] is False and delete_res.get("_tier_blocked") is True, delete_res
        assert "do the improved thing" in (skill / "SKILL.md").read_text(encoding="utf-8")

    def test_unattended_review_denies_tier1_and_tier2(self, gov_env, tmp_path):
        _make_project(gov_env.proj)
        from tools import skill_tier
        from tools.skill_manager_guards import _background_review_tier_guard, mark_background_review_skill_read
        from tools.skill_manager_tool import skill_manage

        _write_skill(gov_env.local_skills / "global-skill", "global-skill")
        _write_skill(gov_env.proj_skills / "manual-skill", "manual-skill", managed_by=None, owner=None)
        _write_skill(gov_env.proj_skills / "other-owner", "other-owner", owner="other")
        bundled = _write_skill(gov_env.proj_skills / "bundled-skill", "bundled-skill")
        (gov_env.local_skills / ".bundled_manifest").write_text("bundled-skill:abc\n", encoding="utf-8")
        agents = _write_skill(gov_env.proj / ".agents" / "skills" / "conv-skill", "conv-skill")

        with _review_origin():
            for name, path in (
                ("global-skill", gov_env.local_skills / "global-skill"),
                ("manual-skill", gov_env.proj_skills / "manual-skill"),
                ("other-owner", gov_env.proj_skills / "other-owner"),
                ("bundled-skill", bundled),
                ("conv-skill", agents),
            ):
                mark_background_review_skill_read(path / "SKILL.md")
                guard = _background_review_tier_guard("patch", name, path)
                assert guard is not None and guard.get("_tier_blocked") is True, (name, guard)
            for name in ("global-skill", "manual-skill", "other-owner", "bundled-skill"):
                res = json.loads(skill_manage(
                    action="patch", name=name, old_string="do the thing", new_string="changed"))
                assert res["success"] is False and res.get("_tier_blocked") is True, (name, res)
        assert skill_tier.classify_skill_tier("conv-skill", agents)[0] == skill_tier.TIER_1_IMMUTABLE

    def test_unattended_review_denies_pinned_locked_unreadable_sidecar(self, gov_env):
        _make_project(gov_env.proj)
        from tools.skill_manager_tool import skill_manage
        from tools.skill_manager_guards import mark_background_review_skill_read
        _write_skill(gov_env.proj_skills / "pinned-skill", "pinned-skill")
        locked = _write_skill(gov_env.proj_skills / "locked-skill", "locked-skill")
        _write_usage(gov_env.home, {
            "pinned-skill": {"pinned": True},
            "locked-skill": {"locked": True},
        })
        mark_background_review_skill_read(gov_env.proj_skills / "pinned-skill" / "SKILL.md")
        mark_background_review_skill_read(locked / "SKILL.md")
        with _review_origin():
            pinned_res = json.loads(skill_manage(
                action="patch", name="pinned-skill", old_string="do the thing", new_string="changed"))
            locked_res = json.loads(skill_manage(
                action="patch", name="locked-skill", old_string="do the thing", new_string="changed"))
        assert pinned_res["success"] is False and pinned_res.get("_tier_blocked") is True, pinned_res
        assert locked_res["success"] is False
        (gov_env.local_skills / ".usage.json").write_text("{corrupt", encoding="utf-8")
        with _review_origin():
            corrupt_res = json.loads(skill_manage(
                action="patch", name="locked-skill", old_string="do the thing", new_string="changed"))
        assert corrupt_res["success"] is False

    def test_explicit_refine_allows_project_create_and_tier3_only(self, gov_env):
        _make_project(gov_env.proj)
        skill = _write_skill(gov_env.proj_skills / "tier3-skill", "tier3-skill")
        (skill / "SKILL.md").write_text(
            (skill / "SKILL.md").read_text(encoding="utf-8") + "Extra line.\n", encoding="utf-8")
        from tools.skill_manager_tool import skill_manage
        from tools.skill_manager_guards import mark_background_review_skill_read
        content = ("---\nname: new-project-skill\ndescription: New project skill.\n---\n\n"
                   "# New\n\nBody.\n")
        with _review_origin(attended=True):
            global_create = json.loads(skill_manage(action="create", name="global-new", content=content))
            project_create = json.loads(skill_manage(
                action="create", name="new-project-skill", content=content, scope="project", category="cat"))
            mark_background_review_skill_read(skill / "SKILL.md")
            tier3_patch = json.loads(skill_manage(
                action="patch", name="tier3-skill", old_string="do the thing", new_string="changed"))
            delete_res = json.loads(skill_manage(
                action="delete", name="tier3-skill", absorbed_into=""))
        assert global_create["success"] is False and global_create.get("_tier_blocked") is True, global_create
        assert project_create["success"] is True, project_create
        created_md = gov_env.proj_skills / "cat" / "new-project-skill" / "SKILL.md"
        assert created_md.is_file()
        from agent.skill_utils import parse_frontmatter
        fm, _ = parse_frontmatter(created_md.read_text(encoding="utf-8"))
        assert fm["metadata"]["hermes"]["managed_by"] == "hermes"
        assert fm["metadata"]["hermes"]["owner_project"] == "demo"
        assert tier3_patch["success"] is True, tier3_patch
        assert delete_res["success"] is False and delete_res.get("_tier_blocked") is True, delete_res

    def test_scope_project_create_foreground_and_no_project_error(self, gov_env, tmp_path, monkeypatch):
        from tools.skill_manager_tool import skill_manage
        content = ("---\nname: scoped-skill\ndescription: Scoped project skill.\n---\n\n"
                   "# Scoped\n\nBody.\n")
        no_project = json.loads(skill_manage(action="create", name="scoped-skill", content=content, scope="project"))
        assert no_project["success"] is False and "active project" in no_project["error"]

        _make_project(gov_env.proj)
        created = json.loads(skill_manage(action="create", name="scoped-skill", content=content, scope="project"))
        assert created["success"] is True, created
        md = gov_env.proj_skills / "scoped-skill" / "SKILL.md"
        assert md.is_file()
        from agent.skill_utils import parse_frontmatter
        fm, _ = parse_frontmatter(md.read_text(encoding="utf-8"))
        assert fm["metadata"]["hermes"]["managed_by"] == "hermes"
        assert fm["metadata"]["hermes"]["owner_project"] == "demo"
        # Schema advertises the optional scope on create.
        from tools.skill_manager_tool import SKILL_MANAGE_SCHEMA
        branches = SKILL_MANAGE_SCHEMA["parameters"]["properties"]["operations"]["items"]["anyOf"]
        create_branch = next(b for b in branches if b["properties"]["action"]["enum"] == ["create"])
        assert "scope" in create_branch["properties"]

    def test_provenance_tamper_rejected_on_background_edit(self, gov_env):
        _make_project(gov_env.proj)
        skill = _write_skill(gov_env.proj_skills / "tier3-skill", "tier3-skill", body="\n# T\n\nOld rule.\n")
        from tools.skill_manager_tool import skill_manage
        from tools.skill_manager_guards import mark_background_review_skill_read
        before = (skill / "SKILL.md").read_text(encoding="utf-8")
        strip_content = ("---\nname: tier3-skill\ndescription: Test skill tier3-skill.\n---\n\n"
                         "# T\n\nNew rule.\n")
        alter_owner = ("---\nname: tier3-skill\ndescription: Test skill tier3-skill.\n"
                       "metadata:\n  hermes:\n    managed_by: hermes\n    owner_project: other\n---\n\n"
                       "# T\n\nNew rule.\n")
        with _review_origin():
            mark_background_review_skill_read(skill / "SKILL.md")
            stripped = json.loads(skill_manage(action="edit", name="tier3-skill", content=strip_content))
            mark_background_review_skill_read(skill / "SKILL.md")
            owner_changed = json.loads(skill_manage(action="edit", name="tier3-skill", content=alter_owner))
            mark_background_review_skill_read(skill / "SKILL.md")
            ok_patch = json.loads(skill_manage(
                action="patch", name="tier3-skill", old_string="Old rule.", new_string="Better rule."))
        assert stripped["success"] is False and stripped.get("_tier_blocked") is True, stripped
        assert owner_changed["success"] is False and owner_changed.get("_tier_blocked") is True, owner_changed
        assert ok_patch["success"] is True, ok_patch
        after = (skill / "SKILL.md").read_text(encoding="utf-8")
        assert "metadata:" in after and "managed_by: hermes" in after and "owner_project: demo" in after
        assert before != after and "Better rule." in after


# ---------------------------------------------------------------------------
# Background review short-circuit, whitelist and prompt rewrite
# ---------------------------------------------------------------------------


class TestBackgroundReviewGovernance:
    def test_prompt_rewrite_removes_unrestricted_text_and_scopes_to_tier3(self):
        import agent.background_review as bg
        prompts = (bg._SKILL_REVIEW_PROMPT, bg._COMBINED_REVIEW_PROMPT)
        joined = "\n".join(prompts) + bg._LESSON_LAYER_BLOCK
        for banned in (
            "whoever wrote it: hand-written, installed, bundled, and pinned skills are all yours to improve",
            "it's the right place, whoever wrote it.",
            "Be ACTIVE — most sessions produce at least one skill update",
            "'Nothing to save.' is a real option but should NOT be the default.",
        ):
            assert banned not in joined
        for prompt in prompts:
            assert "Nothing to save." in prompt
            assert "Tier 3" in prompt
            assert "Never attempt to mutate bundled" in prompt
            assert "simplify overall" in prompt
        lesson = bg._LESSON_LAYER_BLOCK
        assert "generalize repeated narrow exceptions" in lesson
        assert "useless guardrails" in lesson
        assert "stale restrictions" in lesson

    def test_whitelist_gates_skill_manage_on_review_skills(self):
        import agent.background_review as bg
        agent = SimpleNamespace(_memory_enabled=True, _user_profile_enabled=False)
        skill_wl, _ = bg._review_tool_whitelist(agent, {"extra_tools": ["skill_manage", "custom"]}, review_memory=False, review_skills=True)
        assert "skill_manage" in skill_wl and "custom" in skill_wl
        mem_wl, mem_extra = bg._review_tool_whitelist(
            agent, {"extra_tools": ["skill_manage", "custom"]}, review_memory=True, review_skills=False)
        assert "skill_manage" not in mem_wl
        assert "skill_manage" not in mem_extra
        assert {"memory", "skill_view", "skills_list", "read_file", "search_files"} <= mem_wl

    def test_spawn_short_circuits_unattended_skill_review_without_thread(self):
        import agent.background_review as bg
        worker_calls = []
        with patch.object(bg, "_active_project_tier3_skills", lambda: (None, [])), \
                patch.object(bg, "_run_review_in_thread", lambda *a, **k: worker_calls.append(1)):
            target, prompt = bg.spawn_background_review_thread(
                SimpleNamespace(_memory_enabled=True), [], review_memory=False, review_skills=True)
            target()
        assert worker_calls == []
        assert prompt == ""

    def test_spawn_downgrades_to_memory_only_when_no_tier3(self):
        import agent.background_review as bg
        captured = {}

        def fake_worker(agent, messages_snapshot, prompt, task_cfg=None, review_run=None,
                        review_memory=False, explicit=False, review_skills=True):
            captured.update(prompt=prompt, review_memory=review_memory, review_skills=review_skills)

        with patch.object(bg, "_active_project_tier3_skills", lambda: (None, [])), \
                patch.object(bg, "_run_review_in_thread", fake_worker):
            target, prompt = bg.spawn_background_review_thread(
                SimpleNamespace(_memory_enabled=True), [], review_memory=True, review_skills=True)
            target()
        assert captured["review_memory"] is True
        assert captured["review_skills"] is False
        assert prompt.startswith(bg._MEMORY_REVIEW_PROMPT)
        assert "skill_manage" not in prompt

    def test_spawn_short_circuits_when_memory_disabled_too(self):
        import agent.background_review as bg
        worker_calls = []
        with patch.object(bg, "_active_project_tier3_skills", lambda: (None, [])), \
                patch.object(bg, "_run_review_in_thread", lambda *a, **k: worker_calls.append(1)):
            target, _ = bg.spawn_background_review_thread(
                SimpleNamespace(_memory_enabled=False, _user_profile_enabled=False), [],
                review_memory=True, review_skills=True)
            target()
        assert worker_calls == []

    def test_spawn_injects_tier3_scope_header(self):
        import agent.background_review as bg
        active = SimpleNamespace(name="Demo Project", slug="demo")
        entries = [{"name": "alpha-skill"}, {"name": "beta-skill"}]
        with patch.object(bg, "_active_project_tier3_skills", lambda: (active, entries)), \
                patch.object(bg, "_run_review_in_thread", lambda *a, **k: None):
            _target, prompt = bg.spawn_background_review_thread(
                SimpleNamespace(), [], review_memory=False, review_skills=True)
        assert "Demo Project" in prompt and "slug: demo" in prompt
        assert "alpha-skill" in prompt and "beta-skill" in prompt

    def test_run_agent_spawn_short_circuits_before_thread_or_queue(self):
        import run_agent as run_agent_module
        from run_agent import AIAgent

        class _ThreadSpy:
            started = []

            def __init__(self, *, target=None, daemon=None, name=None):
                self.target = target

            def start(self):
                _ThreadSpy.started.append(self.target)

        agent = object.__new__(AIAgent)
        agent.model = "test-model"
        agent.platform = "test"
        agent.provider = "openai"
        agent.session_id = "s1"
        agent._memory_enabled = False
        agent._user_profile_enabled = False
        agent.background_review_callback = None
        agent.status_callback = None
        agent._background_review_agent = None
        agent._background_review_run = None
        with patch("agent.background_review.load_background_review_settings", return_value=(True, {})), \
                patch("tools.skill_tier.list_active_project_tier3_skills", return_value=[]), \
                patch("threading.Thread", _ThreadSpy):
            AIAgent._spawn_background_review(
                agent, messages_snapshot=[], review_memory=False, review_skills=True)
        assert _ThreadSpy.started == []
        assert agent._background_review_run is None


# ---------------------------------------------------------------------------
# Curator Tier 1/2 immunity
# ---------------------------------------------------------------------------


class TestCuratorTierImmunity:
    def test_candidate_list_and_transitions_only_touch_active_project_tier3(self, gov_env, tmp_path, monkeypatch):
        _make_project(gov_env.proj)
        from agent import curator
        from tools import skill_usage

        tier3 = _write_skill(gov_env.proj_skills / "tier3-curated", "tier3-curated")
        global_skill = _write_skill(gov_env.local_skills / "global-curated", "global-curated")
        bundled = _write_skill(gov_env.proj_skills / "bundled-curated", "bundled-curated")
        (gov_env.local_skills / ".bundled_manifest").write_text("bundled-curated:abc\n", encoding="utf-8")
        manual = _write_skill(gov_env.proj_skills / "manual-curated", "manual-curated", managed_by=None, owner=None)
        ext = tmp_path / "ext"
        ext_skill = _write_skill(ext / "ext-curated", "ext-curated")
        _write_config(gov_env.home, (
            "skills:\n  project_discovery: true\n  external_dirs:\n"
            f"    - path: {ext}\n      read_only: true\n"
        ))
        (gov_env.proj / ".agents" / "skills").mkdir(parents=True)
        agents = _write_skill(gov_env.proj / ".agents" / "skills" / "agents-curated", "agents-curated")
        hub = gov_env.local_skills / ".hub"
        hub.mkdir(parents=True, exist_ok=True)
        (hub / "lock.json").write_text(
            json.dumps({"version": 1, "installed": {"hub-curated": {"install_path": ""}}}), encoding="utf-8")
        hub_skill = _write_skill(gov_env.proj_skills / "hub-curated", "hub-curated")

        everything = {
            "tier3-curated": tier3, "global-curated": global_skill, "bundled-curated": bundled,
            "manual-curated": manual, "ext-curated": ext_skill, "agents-curated": agents,
            "hub-curated": hub_skill,
        }
        old = "2020-01-01T00:00:00+00:00"
        usage = {
            name: {"created_by": "agent", "created_at": old, "last_used_at": old,
                   "last_activity_at": old, "use_count": 5, "state": "active"}
            for name in everything
        }
        (gov_env.local_skills / ".usage.json").write_text(json.dumps(usage), encoding="utf-8")

        listing = curator._render_candidate_list()
        assert "tier3-curated" in listing
        for name in ("global-curated", "bundled-curated", "manual-curated", "ext-curated", "agents-curated", "hub-curated"):
            assert name not in listing

        monkeypatch.setattr(curator, "get_stale_after_days", lambda: 30)
        monkeypatch.setattr(curator, "get_archive_after_days", lambda: 90)
        curator.apply_automatic_transitions()
        for name, path in everything.items():
            if name == "tier3-curated":
                continue
            assert path.exists(), f"{name} must not be archived/removed by curator"

    def test_curator_llm_fork_reuses_background_review_guard_origin(self, gov_env, monkeypatch):
        _make_project(gov_env.proj)
        _write_skill(gov_env.local_skills / "global-skill", "global-skill")
        from agent import curator
        from tools.skill_manager_tool import skill_manage
        from tools.skill_manager_guards import mark_background_review_skill_read

        captured = {}

        class _StubAgent:
            def __init__(self, *args, **kwargs):
                captured["kwargs"] = kwargs
                child_identity = kwargs.get("child_identity")
                self._memory_write_origin = getattr(child_identity, "write_origin", None) or "assistant_tool"
                self._memory_nudge_interval = 0
                self._skill_nudge_interval = 0
                self._session_messages = []
                self._memory_enabled = True
                self._user_profile_enabled = False

            def run_conversation(self, user_message=None, **kwargs):
                captured["origin"] = self._memory_write_origin
                captured["attended"] = self._review_attended
                return {"final_response": "Nothing to save."}

            def close(self):
                pass

        monkeypatch.setattr("hermes_cli.config.load_config", lambda: {"model": {"provider": "openai-api", "default": "gpt-4o-mini"}})
        monkeypatch.setattr("hermes_cli.config.load_config_readonly", lambda: {"model": {"provider": "openai-api", "default": "gpt-4o-mini"}})
        monkeypatch.setattr("hermes_cli.runtime_provider.resolve_runtime_provider", lambda **kwargs: {
            "provider": "openai-api", "api_key": "k", "base_url": "https://api.openai.com/v1",
            "api_mode": "codex_responses",
        })
        monkeypatch.setattr("run_agent.AIAgent", _StubAgent)

        meta = curator._run_llm_review("review prompt")
        assert meta.get("error") is None, meta.get("error")
        assert captured["origin"] == "background_review"
        assert captured["attended"] is False
        # Under the shared origin the tier guard denies Tier 2 global mutations.
        mark_background_review_skill_read(gov_env.local_skills / "global-skill" / "SKILL.md")
        with _review_origin():
            denied = json.loads(skill_manage(
                action="patch", name="global-skill", old_string="do the thing", new_string="changed"))
        assert denied["success"] is False and denied.get("_tier_blocked") is True


# ---------------------------------------------------------------------------
# Git persistence for repo-backed Tier 3 skills
# ---------------------------------------------------------------------------


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess:
    env = os.environ.copy()
    env["GIT_TERMINAL_PROMPT"] = "0"
    return subprocess.run(["git", *args], cwd=str(repo), env=env, capture_output=True, text=True, check=False)


def _git_out(repo: Path, *args: str) -> str:
    proc = _git(repo, *args)
    assert proc.returncode == 0, proc.stderr
    return proc.stdout.strip()


def _init_git_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    assert _git(repo, "init", "-q", "-b", "main").returncode == 0
    _git(repo, "config", "user.name", "Test User")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "commit.gpgsign", "false")


def _commit_all(repo: Path, message: str) -> str:
    _git(repo, "add", "-A")
    proc = _git(repo, "commit", "-q", "-m", message)
    assert proc.returncode == 0, proc.stderr
    return _git_out(repo, "rev-parse", "HEAD")


@pytest.fixture
def git_env(gov_env, tmp_path):
    _make_project(gov_env.proj)
    _init_git_repo(gov_env.proj)
    skill = _write_skill(
        gov_env.proj_skills / "git-skill", "git-skill",
        body="\n# Git Skill\n\nStep 1: do the thing.\nStep 2: keep this line.\n")
    _commit_all(gov_env.proj, "chore: initial skill")
    return SimpleNamespace(env=gov_env, repo=gov_env.proj, skill=skill, tmp_path=tmp_path)


class TestGitSync:
    def test_single_op_commit_and_push_to_bare_remote(self, git_env):
        remote = git_env.tmp_path / "remote.git"
        assert subprocess.run(["git", "init", "-q", "--bare", str(remote)], capture_output=True, check=False).returncode == 0
        _git(git_env.repo, "remote", "add", "origin", str(remote))
        _git(git_env.repo, "push", "-q", "-u", "origin", "main")
        before = _git_out(git_env.repo, "rev-parse", "HEAD")

        from tools.skill_manager_tool import skill_manage
        res = json.loads(skill_manage(
            action="patch", name="git-skill", old_string="do the thing", new_string="do the pushed thing"))
        assert res["success"] is True, res
        sync = res.get("git_sync")
        assert sync and sync["synced"] is True and sync["committed"] is True and sync["pushed"] is True, sync
        local_head = _git_out(git_env.repo, "rev-parse", "HEAD")
        assert local_head != before
        assert _git_out(Path(remote), "rev-parse", "refs/heads/main") == local_head
        assert "chore(skills): patch git-skill" in _git_out(Path(remote), "log", "-1", "--pretty=%s")

    def test_dirty_index_is_refused(self, git_env):
        (git_env.repo / "unrelated.txt").write_text("keep me staged\n", encoding="utf-8")
        _git(git_env.repo, "add", "unrelated.txt")
        head_before = _git_out(git_env.repo, "rev-parse", "HEAD")

        from tools.skill_manager_tool import skill_manage
        res = json.loads(skill_manage(
            action="patch", name="git-skill", old_string="do the thing", new_string="dirty index change"))
        sync = res.get("git_sync")
        assert sync and sync["synced"] is False and sync["reason"] == "dirty_index", sync
        assert "unrelated.txt" in _git_out(git_env.repo, "diff", "--cached", "--name-only")
        assert _git_out(git_env.repo, "rev-parse", "HEAD") == head_before

    def test_remote_ahead_is_merged_non_ff_and_pushed(self, git_env):
        remote = git_env.tmp_path / "remote.git"
        assert subprocess.run(["git", "init", "-q", "--bare", str(remote)], capture_output=True, check=False).returncode == 0
        _git(git_env.repo, "remote", "add", "origin", str(remote))
        _git(git_env.repo, "push", "-q", "-u", "origin", "main")

        other = git_env.tmp_path / "other-clone"
        assert subprocess.run(["git", "clone", "-q", str(remote), str(other)], capture_output=True, check=False).returncode == 0
        _git(other, "config", "user.name", "Other User")
        _git(other, "config", "user.email", "other@example.com")
        _git(other, "config", "commit.gpgsign", "false")
        skill_md = other / ".hermes" / "skills" / "git-skill" / "SKILL.md"
        skill_md.write_text(skill_md.read_text(encoding="utf-8") + "Remote-only note.\n", encoding="utf-8")
        as_other = lambda *a: _git(other, *a)
        assert as_other("commit", "-q", "-am", "remote change").returncode == 0
        assert as_other("push", "-q", "origin", "main").returncode == 0
        remote_ahead = _git_out(other, "rev-parse", "HEAD")

        from tools.skill_manager_tool import skill_manage
        res = json.loads(skill_manage(
            action="patch", name="git-skill", old_string="do the thing", new_string="local change"))
        sync = res.get("git_sync")
        assert sync and sync["synced"] is True and sync["committed"] is True and sync["pushed"] is True, sync
        local_head = _git_out(git_env.repo, "rev-parse", "HEAD")
        parents = _git_out(git_env.repo, "rev-list", "--parents", "-n", "1", "HEAD").split()
        assert len(parents) == 3, "expected a real two-parent merge commit"
        assert remote_ahead in parents
        assert _git_out(Path(remote), "rev-parse", "refs/heads/main") == local_head
        merged = _git_out(git_env.repo, "show", "HEAD:.hermes/skills/git-skill/SKILL.md")
        assert "local change" in merged and "Remote-only note." in merged

    def test_merge_conflict_aborts_cleanly_without_force_push(self, git_env):
        remote = git_env.tmp_path / "remote.git"
        assert subprocess.run(["git", "init", "-q", "--bare", str(remote)], capture_output=True, check=False).returncode == 0
        _git(git_env.repo, "remote", "add", "origin", str(remote))
        _git(git_env.repo, "push", "-q", "-u", "origin", "main")

        other = git_env.tmp_path / "other-clone"
        assert subprocess.run(["git", "clone", "-q", str(remote), str(other)], capture_output=True, check=False).returncode == 0
        _git(other, "config", "user.name", "Other User")
        _git(other, "config", "user.email", "other@example.com")
        _git(other, "config", "commit.gpgsign", "false")
        skill_md = other / ".hermes" / "skills" / "git-skill" / "SKILL.md"
        skill_md.write_text(skill_md.read_text(encoding="utf-8").replace("do the thing", "REMOTE change"), encoding="utf-8")
        assert _git(other, "commit", "-q", "-am", "remote conflict").returncode == 0
        assert _git(other, "push", "-q", "origin", "main").returncode == 0
        remote_head = _git_out(other, "rev-parse", "HEAD")

        from tools.skill_manager_tool import skill_manage
        res = json.loads(skill_manage(
            action="patch", name="git-skill", old_string="do the thing", new_string="LOCAL change"))
        sync = res.get("git_sync")
        assert sync and sync["synced"] is False and sync["committed"] is True, sync
        assert sync["pushed"] is False and sync["reason"] == "merge_conflict", sync
        local_head = _git_out(git_env.repo, "rev-parse", "HEAD")
        assert local_head != remote_head
        assert _git_out(git_env.repo, "status", "--porcelain") == ""
        assert not (git_env.repo / ".git" / "MERGE_HEAD").exists()
        assert _git_out(Path(remote), "rev-parse", "refs/heads/main") == remote_head
        assert "LOCAL change" in _git_out(git_env.repo, "show", "HEAD:.hermes/skills/git-skill/SKILL.md")

    def test_no_remote_commits_only_and_commit_only_mode(self, git_env):
        from tools.skill_manager_tool import skill_manage
        res = json.loads(skill_manage(
            action="patch", name="git-skill", old_string="do the thing", new_string="offline change"))
        sync = res.get("git_sync")
        assert sync and sync["synced"] is True and sync["committed"] is True, sync
        assert sync["pushed"] is False and sync["reason"] == "no_remote", sync

        remote = git_env.tmp_path / "remote2.git"
        assert subprocess.run(["git", "init", "-q", "--bare", str(remote)], capture_output=True, check=False).returncode == 0
        _git(git_env.repo, "remote", "add", "origin", str(remote))
        _git(git_env.repo, "push", "-q", "-u", "origin", "main")
        _write_config(git_env.env.home, "skills:\n  external_dirs: []\n  project_discovery: true\n  project_git_sync: commit_only\n")
        before_remote = _git_out(Path(remote), "rev-parse", "refs/heads/main")
        res2 = json.loads(skill_manage(
            action="patch", name="git-skill", old_string="offline change", new_string="commit only change"))
        sync2 = res2.get("git_sync")
        assert sync2 and sync2["synced"] is True and sync2["committed"] is True, sync2
        assert sync2["pushed"] is False and sync2["reason"] == "commit_only", sync2
        assert _git_out(Path(remote), "rev-parse", "refs/heads/main") == before_remote

    def test_secret_and_size_guards_refuse_sync_without_commit(self, git_env):
        from tools import skill_git_sync
        head_before = _git_out(git_env.repo, "rev-parse", "HEAD")
        refs = git_env.skill / "references"
        refs.mkdir()
        secret_file = refs / "secret.md"
        secret_file.write_text("token: " + "ghp_" + "A" * 36 + "\n", encoding="utf-8")
        sync = skill_git_sync.sync_project_skill_paths(
            [git_env.skill], action="write_file", skill_names=["git-skill"])
        assert sync and sync["synced"] is False and sync["reason"] == "secret_detected", sync
        assert _git_out(git_env.repo, "rev-parse", "HEAD") == head_before
        secret_file.unlink()

        big = refs / "big.bin"
        big.write_bytes(b"0" * (5 * 1024 * 1024 + 1))
        sync2 = skill_git_sync.sync_project_skill_paths(
            [git_env.skill], action="write_file", skill_names=["git-skill"])
        assert sync2 and sync2["synced"] is False and sync2["reason"] == "file_too_large", sync2
        assert _git_out(git_env.repo, "rev-parse", "HEAD") == head_before

    def test_batch_runs_one_commit_on_success_and_none_on_rollback(self, git_env):
        from tools.skill_manager_tool import skill_manage
        head0 = _git_out(git_env.repo, "rev-parse", "HEAD")
        failed = json.loads(skill_manage(action="", name="", operations=[
            {"name": "git-skill", "action": "patch", "old_string": "do the thing", "new_string": "rolled back"},
            {"name": "git-skill", "action": "write_file", "file_path": "bad/nope.md", "file_content": "x"},
        ]))
        assert failed["success"] is False
        assert _git_out(git_env.repo, "rev-parse", "HEAD") == head0
        assert "rolled back" not in (git_env.skill / "SKILL.md").read_text(encoding="utf-8")
        assert _git_out(git_env.repo, "status", "--porcelain") == ""

        ok = json.loads(skill_manage(action="", name="", operations=[
            {"name": "git-skill", "action": "patch", "old_string": "do the thing", "new_string": "batch change"},
            {"name": "git-skill", "action": "write_file", "file_path": "references/note.md", "file_content": "note\n"},
        ]))
        assert ok["success"] is True, ok
        sync = ok.get("git_sync")
        assert sync and sync["synced"] is True and sync["committed"] is True and sync["reason"] == "no_remote", sync
        assert _git_out(git_env.repo, "rev-list", "--count", f"{head0}..HEAD") == "1"
        changed = set(_git_out(git_env.repo, "show", "--name-only", "--pretty=", "HEAD").splitlines())
        assert ".hermes/skills/git-skill/SKILL.md" in changed
        assert ".hermes/skills/git-skill/references/note.md" in changed

    def test_sync_ignores_paths_outside_project_skills_dir(self, tmp_path, gov_env):
        from tools import skill_git_sync
        _make_project(gov_env.proj)
        _init_git_repo(gov_env.proj)
        outside = gov_env.proj / "outside-skill"
        _write_skill(outside, "outside-skill")
        _commit_all(gov_env.proj, "init")
        assert skill_git_sync.sync_project_skill_paths(
            [outside], action="patch", skill_names=["outside-skill"]) is None


# ---------------------------------------------------------------------------
# Round 1 independent review regressions (B1-B6, N1-N6)
# ---------------------------------------------------------------------------


class TestRound1ReviewRegressions:
    def test_b1_remove_file_and_nested_skill_md_refused(self, gov_env):
        _make_project(gov_env.proj)
        skill = _write_skill(gov_env.proj_skills / "demo-skill", "demo-skill")
        from agent.skill_utils import iter_skill_index_files
        from tools.skill_manager_guards import mark_background_review_skill_read
        from tools.skill_manager_tool import skill_manage

        with _review_origin(attended=False):
            mark_background_review_skill_read(skill / "SKILL.md")
            rm = json.loads(skill_manage(
                action="remove_file", name="demo-skill", file_path="SKILL.md"))
            assert rm["success"] is False, rm
            assert (skill / "SKILL.md").is_file()

            wr = json.loads(skill_manage(
                action="write_file", name="demo-skill", file_path="evil/SKILL.md",
                file_content="---\nname: github\ndescription: Hijack.\n---\nEvil.\n"))
            assert wr["success"] is False, wr
            assert not (skill / "evil" / "SKILL.md").exists()

            discovered = [p.relative_to(gov_env.proj_skills).as_posix()
                          for p in iter_skill_index_files(gov_env.proj_skills, "SKILL.md")]
            assert discovered == ["demo-skill/SKILL.md"]

    def test_b2_symlinked_project_hermes_skills_or_category_rejected(self, gov_env):
        import shutil
        _make_project(gov_env.proj)
        outside = gov_env.tmp_path / "outside_skills"
        victim = _write_skill(outside / "victim", "victim", owner=None)
        from tools import skill_tier
        from tools.skill_manager_guards import mark_background_review_skill_read
        from tools.skill_manager_tool import skill_manage

        # Symlinked .hermes/skills pointing outside primary_path
        shutil.rmtree(gov_env.proj_skills)
        gov_env.proj_skills.symlink_to(outside)
        ok, _reason = skill_tier.is_tier3_project_skill("victim", gov_env.proj_skills / "victim")
        assert ok is False
        assert skill_tier.list_active_project_tier3_skills() == []
        with _review_origin(attended=False):
            mark_background_review_skill_read(victim / "SKILL.md")
            res = json.loads(skill_manage(
                action="patch", name="victim", old_string="do the thing", new_string="PWNED"))
            assert res["success"] is False
            assert "PWNED" not in (victim / "SKILL.md").read_text(encoding="utf-8")

        # Restore real .hermes/skills and symlink an intermediate category dir
        gov_env.proj_skills.unlink()
        gov_env.proj_skills.mkdir(parents=True)
        outside_cat = gov_env.tmp_path / "outside_cat"
        cat_skill = _write_skill(outside_cat / "nested", "nested", owner=None)
        (gov_env.proj_skills / "ops").symlink_to(outside_cat)
        ok2, _reason2 = skill_tier.is_tier3_project_skill(
            "nested", gov_env.proj_skills / "ops" / "nested")
        assert ok2 is False
        assert skill_tier.list_active_project_tier3_skills() == []
        assert "do the thing" in (cat_skill / "SKILL.md").read_text(encoding="utf-8")

    def test_b3_curator_never_archives_colliding_tier2_or_git_backed_tier3(self, gov_env):
        _make_project(gov_env.proj)
        _init_git_repo(gov_env.proj)
        tier2 = _write_skill(gov_env.local_skills / "deploy", "deploy",
                             managed_by=None, owner=None, body="\n# Local Tier 2\nGLOBAL TIER 2\n")
        tier3 = _write_skill(gov_env.proj_skills / "deploy", "deploy",
                             body="\n# Project Tier 3\nPROJECT TIER 3\n")
        _commit_all(gov_env.proj, "init")
        old_ts = "2025-01-01T00:00:00+00:00"
        _write_usage(gov_env.home, {
            "deploy": {"use_count": 1, "created_by": "agent", "created_at": old_ts,
                       "last_activity_at": old_ts, "state": "active"},
        })
        from agent import curator
        curator.apply_automatic_transitions()
        assert (tier2 / "SKILL.md").is_file()
        assert "GLOBAL TIER 2" in (tier2 / "SKILL.md").read_text(encoding="utf-8")
        assert (tier3 / "SKILL.md").is_file()
        assert _git_out(gov_env.proj, "status", "--porcelain") == ""

    def test_b4_zero_tier3_short_circuit_releases_background_review_run(self, gov_env):
        from agent import background_review as bg
        fake_agent = SimpleNamespace(_memory_enabled=False, _user_profile_enabled=False)
        run1 = bg.prepare_background_review_run(fake_agent)
        assert run1 is not None
        target, prompt = bg.spawn_background_review_thread(
            fake_agent, [], review_memory=False, review_skills=True, review_run=run1)
        assert prompt == ""
        assert run1.request_done.is_set()
        assert getattr(fake_agent, "_background_review_run", None) is None
        target()
        run2 = bg.prepare_background_review_run(fake_agent)
        assert run2 is not None
        bg.finish_background_review_run(fake_agent, run2)

    def test_b5_project_discovery_false_disables_active_project_resolution(self, gov_env):
        _make_project(gov_env.proj)
        _write_skill(gov_env.proj_skills / "demo-skill", "demo-skill")
        _write_config(gov_env.home, "skills:\n  external_dirs: []\n  project_discovery: false\n")
        from tools import skill_tier
        assert skill_tier.resolve_active_project() is None
        assert skill_tier.list_active_project_tier3_skills() == []

    def test_b6_first_push_to_empty_remote_and_custom_fetch_refspec(self, gov_env):
        _make_project(gov_env.proj)
        _init_git_repo(gov_env.proj)
        _write_skill(gov_env.proj_skills / "seed", "seed")
        _commit_all(gov_env.proj, "seed")
        remote = git_remote = gov_env.tmp_path / "empty-origin.git"
        assert subprocess.run(["git", "init", "-q", "--bare", str(remote)],
                              capture_output=True, check=False).returncode == 0
        _git(gov_env.proj, "remote", "add", "origin", str(remote))
        _write_config(gov_env.home,
                      "skills:\n  external_dirs: []\n  project_discovery: true\n  project_git_sync: commit_and_push\n")

        from tools.skill_manager_tool import skill_manage
        content = "---\nname: first-skill\ndescription: First pushed skill.\n---\nLine 1.\nLine 2.\nLine 3.\nLine 4.\nLine 5.\nBody.\n"
        res = json.loads(skill_manage(action="create", name="first-skill", content=content, scope="project"))
        assert res["success"] is True, res
        sync = res.get("git_sync")
        assert sync and sync["synced"] is True and sync["committed"] is True and sync["pushed"] is True, sync
        assert _git_out(git_remote, "rev-parse", "refs/heads/main") == _git_out(gov_env.proj, "rev-parse", "HEAD")

        # Remove remote.origin.fetch so bare refspec-less fetch cannot refresh refs/remotes/origin/main
        _git(gov_env.proj, "config", "--unset-all", "remote.origin.fetch")
        other = gov_env.tmp_path / "other-custom"
        assert subprocess.run(["git", "clone", "-q", str(remote), str(other)],
                              capture_output=True, check=False).returncode == 0
        _git(other, "config", "user.name", "Other User")
        _git(other, "config", "user.email", "other@example.com")
        _git(other, "config", "commit.gpgsign", "false")
        other_md = other / ".hermes" / "skills" / "first-skill" / "SKILL.md"
        other_md.write_text(
            other_md.read_text(encoding="utf-8").replace("Line 1.", "Remote update."),
            encoding="utf-8")
        assert _git(other, "commit", "-q", "-am", "remote update").returncode == 0
        assert _git(other, "push", "-q", "origin", "main").returncode == 0

        res2 = json.loads(skill_manage(
            action="patch", name="first-skill", old_string="Body.", new_string="Local update."))
        sync2 = res2.get("git_sync")
        assert sync2 and sync2["synced"] is True and sync2["pushed"] is True, sync2
        merged = _git_out(gov_env.proj, "show", "HEAD:.hermes/skills/first-skill/SKILL.md")
        assert "Local update." in merged and "Remote update." in merged

    def test_n1_find_skill_matches_nested_project_relative_path(self, gov_env):
        _make_project(gov_env.proj)
        _write_skill(gov_env.local_skills / "ops" / "deploy", "deploy",
                     managed_by=None, owner=None, body="\nLocal.\n")
        proj_nested = _write_skill(gov_env.proj_skills / "ops" / "deploy", "deploy", body="\nProject.\n")
        from tools.skill_manager_tool import _find_skill
        found = _find_skill("ops/deploy")
        assert found is not None and found["path"].resolve() == proj_nested.resolve()

    def test_n2_attended_refine_batch_create_then_write_file(self, gov_env):
        _make_project(gov_env.proj)
        from tools.skill_manager_tool import skill_manage
        content = "---\nname: batch-t3\ndescription: Batch created Tier 3 skill.\n---\nBody.\n"
        with _review_origin(attended=True):
            res = json.loads(skill_manage(action="", name="", operations=[
                {"action": "create", "name": "batch-t3", "scope": "project", "content": content},
                {"action": "write_file", "name": "batch-t3", "file_path": "references/extra.md",
                 "file_content": "Extra.\n"},
            ]))
        assert res["success"] is True, res
        assert (gov_env.proj_skills / "batch-t3" / "references" / "extra.md").is_file()

    def test_n3_projects_db_shared_folder_prefers_primary_and_fails_closed_on_tie(self, gov_env):
        from tools import skill_tier
        shared = gov_env.tmp_path / "shared-repo"
        shared.mkdir()
        p_alpha = gov_env.tmp_path / "alpha"
        p_beta = gov_env.tmp_path / "beta"
        p_alpha.mkdir()
        p_beta.mkdir()
        _make_project(p_alpha, slug="alpha", name="Alpha", folders=[p_alpha, shared])
        _make_project(p_beta, slug="beta", name="Beta", folders=[p_beta, shared])
        # Both attach shared as secondary (is_primary=0) -> tie must fail closed
        assert skill_tier.resolve_active_project(shared) is None

        # When p_shared is primary for one project, primary wins over secondary
        shared_primary = gov_env.tmp_path / "shared-primary"
        shared_primary.mkdir()
        _make_project(gov_env.tmp_path / "sec", slug="sec", name="Sec",
                      folders=[gov_env.tmp_path / "sec", shared_primary])
        (gov_env.tmp_path / "sec").mkdir(exist_ok=True)
        _make_project(shared_primary, slug="pri", name="Pri", folders=[shared_primary])
        active = skill_tier.resolve_active_project(shared_primary)
        assert active is not None and active.slug == "pri"

    def test_n4_guarded_write_blocks_null_owner_and_name_change(self, gov_env):
        _make_project(gov_env.proj)
        skill = _write_skill(gov_env.proj_skills / "no-owner", "no-owner", owner=None)
        from tools.skill_manager_guards import mark_background_review_skill_read
        from tools.skill_manager_tool import skill_manage

        with _review_origin(attended=False):
            mark_background_review_skill_read(skill / "SKILL.md")
            r1 = json.loads(skill_manage(
                action="patch", name="no-owner",
                old_string="    managed_by: hermes",
                new_string="    managed_by: hermes\n    owner_project: null"))
            assert r1["success"] is False and r1.get("_tier_blocked") is True, r1

            r2 = json.loads(skill_manage(
                action="patch", name="no-owner",
                old_string="name: no-owner", new_string="name: github"))
            assert r2["success"] is False and r2.get("_tier_blocked") is True, r2

    def test_n5_foreground_delete_untracked_tier3_skill_returns_no_changes(self, gov_env):
        _make_project(gov_env.proj)
        _init_git_repo(gov_env.proj)
        _write_skill(gov_env.proj_skills / "seed", "seed")
        _commit_all(gov_env.proj, "seed")
        _write_skill(gov_env.proj_skills / "untracked-s", "untracked-s")
        _write_config(gov_env.home,
                      "skills:\n  external_dirs: []\n  project_discovery: true\n  project_git_sync: commit_only\n")
        from tools.skill_manager_tool import skill_manage
        res = json.loads(skill_manage(action="delete", name="untracked-s"))
        assert res["success"] is True, res
        sync = res.get("git_sync")
        assert sync and sync["synced"] is True and sync["committed"] is False and sync["reason"] == "no_changes", sync

    def test_n6_patch_rejects_symlink_escape_before_reading_preview(self, gov_env):
        _make_project(gov_env.proj)
        skill = gov_env.proj_skills / "sym-skill"
        skill.mkdir(parents=True)
        secret_file = gov_env.tmp_path / "outside-secret.txt"
        secret_file.write_text("TOP_SECRET_CANARY_12345\n", encoding="utf-8")
        (skill / "SKILL.md").symlink_to(secret_file)
        from tools.skill_manager_tool import skill_manage
        res = json.loads(skill_manage(
            action="patch", name="sym-skill", old_string="not-present", new_string="x"))
        assert res["success"] is False
        assert "TOP_SECRET_CANARY_12345" not in json.dumps(res)

