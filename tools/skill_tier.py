"""Fail-closed three-tier skill classification.

Tier 1 (immutable): bundled, hub-installed, protected/essential built-ins and
checked-in third-party conventions (``.agents/skills``, manual copies).
Tier 2 (shared): configured ``skills.external_dirs``, global/profile skills,
other projects' skills, pinned or locked skills.
Tier 3 (project): skills owned by the active project's Hermes-created skill
directory (``<primary_path>/.hermes/skills/``) carrying explicit
``metadata.hermes.managed_by: hermes`` provenance.

Only Tier 3 skills are mutable by unattended background review and curator
passes. Every lookup fails closed: any missing, unreadable or corrupt metadata
answers "not Tier 3".
"""

from __future__ import annotations

import logging
import os
import sqlite3
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, Optional
from urllib.parse import quote

logger = logging.getLogger(__name__)

TIER_1_IMMUTABLE = "tier1_immutable"
TIER_2_SHARED = "tier2_shared"
TIER_3_PROJECT = "tier3_project"

_MANAGED_BY_HERMES = "hermes"


@dataclass(frozen=True)
class ActiveProject:
    """The project owning the current session cwd."""

    id: Optional[str]
    slug: str
    name: str
    primary_path: Path
    skills_dir: Path


def _is_path_redirect(path: Path) -> bool:
    try:
        return path.is_symlink() or (hasattr(path, "is_junction") and path.is_junction())
    except OSError:
        return False


def _resolved(path: Path) -> Path:
    try:
        return path.resolve()
    except OSError:
        return path


def _normalize_fs_path(value: Any) -> Optional[str]:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        normalized = os.path.abspath(os.path.expanduser(text))
    except (OSError, ValueError):
        return None
    return normalized.rstrip("/\\") or normalized


def _path_variants(value: Any) -> set[str]:
    normalized = _normalize_fs_path(value)
    if normalized is None:
        return set()
    variants = {normalized}
    try:
        real = os.path.realpath(normalized)
    except OSError:
        real = normalized
    variants.add(real.rstrip("/\\") or real)
    return variants


def _folder_matches(target: str, folder: str) -> bool:
    if target == folder:
        return True
    prefix = folder.rstrip("/\\")
    if not prefix:
        return False
    return target.startswith(prefix + os.sep)


def _projects_db_file() -> Path:
    """The host's shared projects.db (``$HERMES_HOME/projects.db`` on a plain home)."""
    from hermes_cli import projects_db  # health: allow PLC0415 -- projects_db imports agent modules; load lazily
    return projects_db.projects_db_path()


def _projects_profile() -> str:
    try:
        from hermes_cli import projects_db  # health: allow PLC0415 -- projects_db imports agent modules; load lazily
        return projects_db.current_profile()
    except Exception:  # health: allow BLE001 -- profile lookup is best-effort; default profile is the safe fallback
        return "default"


def _read_only_projects_conn(db_path: Path) -> Optional[sqlite3.Connection]:
    """Open *db_path* strictly read-only; never migrate or create the database."""
    try:
        if not db_path.is_file():
            return None
        uri = f"file:{quote(str(db_path), safe='/:')}?mode=ro"
        conn = sqlite3.connect(uri, uri=True, timeout=2.0)
        conn.row_factory = sqlite3.Row
        with suppress(Exception):
            conn.execute("PRAGMA query_only = ON")
        return conn
    except Exception:
        logger.debug("projects.db read-only open failed: %s", db_path, exc_info=True)
        return None


def _project_from_projects_db(cwd: Path) -> Optional[ActiveProject]:
    db_path = _projects_db_file()
    conn = _read_only_projects_conn(db_path)
    if conn is None:
        return None
    try:
        profile = _projects_profile()
        try:
            rows = conn.execute(
                "SELECT pf.project_id AS pid, pf.path AS folder, pf.is_primary AS is_primary, "
                "p.archived AS archived, p.slug AS slug, p.name AS name, p.primary_path AS primary_path "
                "FROM project_folders pf JOIN projects p ON p.id = pf.project_id "
                "WHERE EXISTS (SELECT 1 FROM project_agents pa "
                "WHERE pa.project_id = pf.project_id AND pa.profile = ?)",
                (profile,),
            ).fetchall()
        except sqlite3.Error:
            return None
        targets = _path_variants(cwd)
        if not targets:
            return None
        best_key: Optional[tuple[int, int]] = None
        best_rows: list[sqlite3.Row] = []
        best_pids: set[str] = set()
        for row in rows:
            if row["archived"]:
                continue
            folder_variants = _path_variants(row["folder"])
            if not folder_variants:
                continue
            for target in targets:
                for folder in folder_variants:
                    if _folder_matches(target, folder):
                        key = (len(folder), 1 if row["is_primary"] else 0)
                        if best_key is None or key > best_key:
                            best_key = key
                            best_rows = [row]
                            best_pids = {str(row["pid"])}
                        elif key == best_key and str(row["pid"]) not in best_pids:
                            best_rows.append(row)
                            best_pids.add(str(row["pid"]))
        if len(best_rows) != 1:
            return None
        row = best_rows[0]
        primary_raw = _normalize_fs_path(row["primary_path"])
        if primary_raw is None:
            return None
        primary = Path(primary_raw)
        if _is_path_redirect(primary) or not primary.is_dir():
            return None
        primary_resolved = _resolved(primary)
        slug = str(row["slug"] or "").strip()
        name = str(row["name"] or "").strip()
        if not slug or not name:
            return None
        return ActiveProject(
            id=str(row["pid"]) if row["pid"] else None,
            slug=slug,
            name=name,
            primary_path=primary_resolved,
            skills_dir=primary_resolved / ".hermes" / "skills",
        )
    finally:
        with suppress(Exception):
            conn.close()


def _project_from_trusted_root(cwd: Path) -> Optional[ActiveProject]:
    try:
        from agent import skill_utils as su  # health: allow PLC0415 -- avoid import cycle with skill_utils
        if su._skills_cfg_get("project_discovery") is False:
            return None
        root = su.find_project_root(start=cwd)
        if root is None or not su.is_project_root_trusted(root):
            return None
        root = _resolved(root)
        return ActiveProject(
            id=None,
            slug=root.name,
            name=root.name,
            primary_path=root,
            skills_dir=root / ".hermes" / "skills",
        )
    except Exception:
        logger.debug("trusted project root lookup failed", exc_info=True)
        return None


def resolve_active_project(cwd: Optional[Path] = None) -> Optional[ActiveProject]:
    """Resolve the active project for *cwd* (default: the agent's resolved cwd).

    Primary lookup is a strictly read-only SQLite open on ``projects.db`` matching
    non-archived ``project_folders`` by longest ancestor path. Fallback (when no
    projects.db match and ``skills.project_discovery`` is not False) accepts a
    ``find_project_root()`` root listed in ``skills.trusted_project_dirs``.
    """
    try:
        from agent import skill_utils as su  # health: allow PLC0415 -- avoid import cycle with skill_utils
        if su._skills_cfg_get("project_discovery") is False:
            return None
    except Exception:  # health: allow BLE001 -- unreadable config fails closed for project resolution
        logger.debug("project_discovery config check failed", exc_info=True)
        return None
    if cwd is None:
        try:
            from agent.runtime_cwd import resolve_agent_cwd  # health: allow PLC0415 -- avoid import cycle/startup cost
            cwd = resolve_agent_cwd()
        except Exception:
            logger.debug("resolve_agent_cwd failed", exc_info=True)
            return None
    try:
        cwd_path = Path(cwd)
        if not str(cwd_path).strip():
            return None
    except (TypeError, ValueError):
        return None
    try:
        active = _project_from_projects_db(cwd_path)
    except Exception:
        logger.debug("projects.db project lookup failed", exc_info=True)
        active = None
    if active is not None:
        return active
    return _project_from_trusted_root(cwd_path)


def _candidate_names(name: str, skill_dir: Path, frontmatter_name: Optional[str] = None) -> set[str]:
    candidates = {str(name or "").strip(), Path(str(name or "")).name, skill_dir.name}
    if frontmatter_name:
        candidates.add(str(frontmatter_name).strip())
    return {c for c in candidates if c}


def _in_external_dirs(path: Path) -> bool:
    from agent import skill_utils as su  # health: allow PLC0415 -- avoid import cycle with skill_utils
    try:
        if su.is_configured_external_dir_path(path):
            return True
    except Exception:  # health: allow BLE001 -- fall back to the directory discovery helper below
        logger.debug("configured external-dir check failed for %s", path, exc_info=True)
    for root in su.get_external_skills_dirs():
        if _resolved(path).is_relative_to(_resolved(root)):
            return True
    return False


def _is_tier1_name(name: str, skill_dir: Path, fm_name: Optional[str] = None) -> Optional[str]:
    from agent.skill_utils import ESSENTIAL_SKILLS  # health: allow PLC0415 -- skill_utils constants resolved at call time
    names = _candidate_names(name, skill_dir, fm_name)
    if names & set(ESSENTIAL_SKILLS):
        return "essential built-in skill"
    from tools import skill_usage  # health: allow PLC0415 -- avoid import cycle with tool modules
    if any(skill_usage.is_protected_builtin(c) for c in names):
        return "protected built-in skill"
    if any(skill_usage.is_hub_installed(c) for c in names):
        return "hub-installed skill"
    if any(skill_usage.is_bundled(c) for c in names):
        return "bundled skill"
    return None


def _usage_flags(names: Iterable[str]) -> tuple[bool, bool, Optional[str]]:
    """``(pinned, locked, error)`` from a strict read of the usage sidecar."""
    try:
        from tools import skill_usage  # health: allow PLC0415 -- avoid import cycle with tool modules
        data = skill_usage._load_usage_strict()
    except Exception as exc:  # health: allow BLE001 -- unreadable sidecar must fail closed
        return False, False, f"usage sidecar unreadable ({type(exc).__name__})"
    pinned = locked = False
    for candidate in names:
        record = data.get(candidate)
        if isinstance(record, dict):
            pinned = pinned or bool(record.get("pinned"))
            locked = locked or bool(record.get("locked"))
    return pinned, locked, None


def _read_skill_frontmatter(skill_dir: Path) -> tuple[Optional[dict[str, Any]], Optional[str]]:
    """Parse SKILL.md inside *skill_dir*; rejects missing/escaping/unreadable files."""
    skill_md = skill_dir / "SKILL.md"
    if _is_path_redirect(skill_md):
        try:
            target = Path(os.path.realpath(skill_md))
            if not target.is_relative_to(_resolved(skill_dir)):
                return None, "SKILL.md symlink escapes the skill directory"
        except OSError:
            return None, "SKILL.md symlink could not be resolved"
    try:
        if not skill_md.is_file():
            return None, "SKILL.md is missing"
        text = skill_md.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeDecodeError) as exc:
        return None, f"SKILL.md unreadable ({type(exc).__name__})"
    try:
        from agent.skill_utils import parse_frontmatter  # health: allow PLC0415 -- skill_utils parser resolved at call time
        frontmatter, _body = parse_frontmatter(text)
    except Exception:  # health: allow BLE001 -- malformed frontmatter fails closed
        return None, "SKILL.md frontmatter could not be parsed"
    if not isinstance(frontmatter, dict):
        return None, "SKILL.md frontmatter is not a mapping"
    return frontmatter, None


def _hermes_metadata(frontmatter: dict[str, Any]) -> dict[str, Any]:
    metadata = frontmatter.get("metadata")
    hermes = metadata.get("hermes") if isinstance(metadata, dict) else None
    return hermes if isinstance(hermes, dict) else {}


def _provenance_ok(hermes: dict[str, Any], active_project: ActiveProject) -> tuple[bool, str]:
    managed_by = hermes.get("managed_by")
    if not isinstance(managed_by, str) or managed_by.strip().casefold() != _MANAGED_BY_HERMES:
        return False, "missing metadata.hermes.managed_by=hermes provenance"
    if "owner_project" in hermes:
        owner = hermes.get("owner_project")
        if not isinstance(owner, str) or owner.strip() != active_project.slug:
            return False, f"owner_project belongs to another project (expected {active_project.slug})"
    return True, "Hermes-created Tier 3 skill"


def _project_tree_redirect_error(active: ActiveProject, target_dir: Optional[Path] = None) -> Optional[str]:
    """Return a refusal reason if any project-skills ancestor or target directory is a symlink/junction."""
    if _is_path_redirect(active.primary_path):
        return "active project primary_path is a symlink/junction"
    dot_hermes = active.primary_path / ".hermes"
    if _is_path_redirect(dot_hermes):
        return "project .hermes directory is a symlink/junction"
    if _is_path_redirect(active.skills_dir):
        return "project .hermes/skills directory is a symlink/junction"
    expected_root = active.primary_path.resolve() / ".hermes" / "skills"
    project_root = active.skills_dir.resolve()
    if project_root != expected_root:
        return "project .hermes/skills directory resolves outside the active project"
    if target_dir is None:
        return None
    if _is_path_redirect(target_dir):
        return "skill directory is a symlink/junction"
    if target_dir.is_relative_to(active.skills_dir):
        cur = target_dir
        while cur != active.skills_dir:
            if _is_path_redirect(cur):
                return "intermediate directory under project .hermes/skills is a symlink/junction"
            if cur.parent == cur:
                break
            cur = cur.parent
    else:
        resolved_dir = target_dir.resolve()
        if resolved_dir.is_relative_to(project_root):
            rel = resolved_dir.relative_to(project_root)
            cur = active.skills_dir
            for part in rel.parts:
                cur = cur / part
                if _is_path_redirect(cur):
                    return "intermediate directory under project .hermes/skills is a symlink/junction"
    return None


def is_tier3_project_skill(
    name: str, skill_dir: Path, *, active_project: Optional[ActiveProject] = None,
) -> tuple[bool, str]:
    """True only when ``(name, skill_dir)`` is provably the active project's Tier 3 skill."""
    try:
        active = active_project if active_project is not None else resolve_active_project()
    except Exception:  # health: allow BLE001 -- active project lookup failure fails closed
        return False, "active project lookup failed"
    if active is None:
        return False, "no active project"
    try:
        target_dir = Path(skill_dir)
        if redirect_err := _project_tree_redirect_error(active, target_dir):
            return False, redirect_err
        resolved_dir = target_dir.resolve()
        project_root = active.skills_dir.resolve()
        if resolved_dir == project_root or not resolved_dir.is_relative_to(project_root):
            return False, "skill directory is outside the active project's .hermes/skills directory"
        if _in_external_dirs(resolved_dir) or _in_external_dirs(target_dir):
            return False, "skill lives in skills.external_dirs"
        frontmatter, fm_error = _read_skill_frontmatter(target_dir)
        if frontmatter is None:
            return False, fm_error or "SKILL.md unreadable"
        fm_name = frontmatter.get("name") if isinstance(frontmatter.get("name"), str) else None
        try:
            tier1 = _is_tier1_name(name, target_dir, fm_name)
        except Exception:  # health: allow BLE001 -- metadata lookup failure fails closed
            return False, "tier-1 skill metadata lookup failed"
        if tier1:
            return False, tier1
        names = _candidate_names(name, target_dir, fm_name)
        pinned, locked, usage_error = _usage_flags(names)
        if usage_error:
            return False, usage_error
        if pinned:
            return False, "skill is pinned"
        if locked:
            return False, "skill is locked"
        try:
            from agent.skill_utils import is_quarantined_project_skill  # health: allow PLC0415 -- scan helper resolved at call time
            if is_quarantined_project_skill(target_dir / "SKILL.md"):
                return False, "skill is quarantined"
        except Exception:  # health: allow BLE001 -- quarantine check failure fails closed
            return False, "quarantine check failed"
        hermes = _hermes_metadata(frontmatter)
        return _provenance_ok(hermes, active)
    except Exception:  # health: allow BLE001 -- classification fails closed on any unexpected error
        logger.debug("tier 3 classification failed closed for %s", name, exc_info=True)
        return False, "classification failed"


def classify_skill_tier(
    name: str, skill_dir: Path, *, active_project: Optional[ActiveProject] = None,
) -> tuple[str, str]:
    """Classify ``(name, skill_dir)`` into one of the three governance tiers."""
    ok, reason = is_tier3_project_skill(name, skill_dir, active_project=active_project)
    if ok:
        return TIER_3_PROJECT, reason
    try:
        target_dir = Path(skill_dir)
        resolved_dir = target_dir.resolve()
        parts = set(target_dir.parts) | set(resolved_dir.parts)
        if ".agents" in parts and "skills" in parts:
            return TIER_1_IMMUTABLE, "checked-in .agents/skills convention"
        frontmatter, _fm_error = _read_skill_frontmatter(target_dir)
        fm_name = None
        if frontmatter is not None and isinstance(frontmatter.get("name"), str):
            fm_name = frontmatter["name"]
        try:
            tier1 = _is_tier1_name(name, target_dir, fm_name)
            if tier1:
                return TIER_1_IMMUTABLE, tier1
        except Exception:  # health: allow BLE001 -- metadata lookup failure fails closed to Tier 1
            return TIER_1_IMMUTABLE, "tier-1 skill metadata lookup failed"
        if _in_external_dirs(resolved_dir) or _in_external_dirs(target_dir):
            return TIER_2_SHARED, "skill lives in skills.external_dirs"
        names = _candidate_names(name, target_dir, fm_name)
        pinned, locked, usage_error = _usage_flags(names)
        if usage_error:
            return TIER_1_IMMUTABLE, usage_error
        if pinned:
            return TIER_2_SHARED, "skill is pinned"
        if locked:
            return TIER_2_SHARED, "skill is locked"
        try:
            active = active_project if active_project is not None else resolve_active_project()
        except Exception:  # health: allow BLE001 -- active project lookup failure fails closed
            active = None
        if active is not None:
            root = active.skills_dir.resolve()
            if resolved_dir.is_relative_to(root):
                hermes = _hermes_metadata(frontmatter or {})
                if hermes.get("managed_by") and str(hermes.get("managed_by")).strip().casefold() == _MANAGED_BY_HERMES:
                    owner = hermes.get("owner_project")
                    if isinstance(owner, str) and owner.strip() and owner.strip() != active.slug:
                        return TIER_2_SHARED, f"belongs to another project ({owner.strip()})"
                return TIER_1_IMMUTABLE, (
                    f"not provably Tier 3 ({reason}); manual or unverified project skill")
        try:
            from agent.skill_utils import get_skills_dir, get_skill_create_dir  # health: allow PLC0415 -- skill_utils roots resolved at call time
            local_roots = [get_skills_dir()]
            create_dir = get_skill_create_dir()
            if create_dir is not None:
                local_roots.append(create_dir)
            if any(resolved_dir.is_relative_to(_resolved(root)) for root in local_roots):
                return TIER_2_SHARED, "global/profile skill not owned by the active project"
        except Exception:  # health: allow BLE001 -- falls through to fail-closed default below
            logger.debug("local profile root check failed for %s", name, exc_info=True)
        return TIER_1_IMMUTABLE, f"fail-closed default ({reason})"
    except Exception:  # health: allow BLE001 -- classification fails closed on any unexpected error
        logger.debug("skill tier classification failed closed for %s", name, exc_info=True)
        return TIER_1_IMMUTABLE, "classification failed"


def list_active_project_tier3_skills(cwd: Optional[Path] = None) -> list[dict[str, Any]]:
    """Non-disabled Tier 3 skills under the active project (``[]`` when none)."""
    try:
        active = resolve_active_project(cwd)
    except Exception:  # health: allow BLE001 -- lookup failure yields no Tier 3 skills
        return []
    if active is None:
        return []
    root = active.skills_dir
    try:
        if _project_tree_redirect_error(active) is not None or not root.is_dir():
            return []
    except OSError:
        return []
    try:
        from agent.skill_utils import get_disabled_skill_names  # health: allow PLC0415 -- skill_utils config resolved at call time
        disabled = get_disabled_skill_names()
    except Exception:  # health: allow BLE001 -- unreadable disabled list yields no disabled names
        disabled = set()
    try:
        from agent.skill_utils import iter_skill_index_files, parse_frontmatter  # health: allow PLC0415 -- skill_utils helpers resolved at call time
    except Exception:  # health: allow BLE001 -- import failure yields no Tier 3 skills
        return []
    found: list[dict[str, Any]] = []
    seen: set[str] = set()
    try:
        skill_mds = list(iter_skill_index_files(root, "SKILL.md"))
    except Exception:  # health: allow BLE001 -- unreadable skills tree yields no Tier 3 skills
        return []
    for skill_md in skill_mds:
        try:
            frontmatter, _body = parse_frontmatter(skill_md.read_text(encoding="utf-8-sig"))
        except Exception:  # health: allow BLE001 -- unreadable/malformed skill metadata is skipped
            continue
        name = str(frontmatter.get("name") or skill_md.parent.name).strip()
        if not name or name in seen:
            continue
        try:
            relative = skill_md.parent.relative_to(root).as_posix()
        except Exception:  # health: allow BLE001 -- relative path only labels the entry; dir name is a safe fallback
            relative = skill_md.parent.name
        if name in disabled or relative in disabled:
            continue
        ok, _reason = is_tier3_project_skill(name, skill_md.parent, active_project=active)
        if not ok:
            continue
        seen.add(name)
        found.append({
            "name": name,
            "path": str(skill_md.parent),
            "skill_md": str(skill_md),
            "relative_path": relative,
            "description": str(frontmatter.get("description", "")),
        })
    return sorted(found, key=lambda entry: entry["name"])
