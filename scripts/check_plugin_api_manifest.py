#!/usr/bin/env python3
"""Check public API spelling, worktree symbol resolution, and generated documentation.

Use the catalog import resolver so moved public modules follow the same compatibility
map as plugin validation. This is static: no plugin code or credential readers run.
"""
from __future__ import annotations

import json
from pathlib import Path
import re
import subprocess
import sys

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from hermes_agent.compat.moves import MOVES
from scripts.ci.catalog_core_imports import Resolver, Tree
from scripts.gen_plugin_api_docs import check as check_docs

_ENTRY = re.compile(r"[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*(?::[A-Za-z_]\w*)?\Z")


class Worktree(Tree):
    """The catalog resolver's read-only tree interface, backed by current files."""

    def __init__(self, root: Path) -> None:
        self.root = root
        listed = subprocess.run(
            ["git", "ls-files", "-z"], cwd=root, check=True,
            capture_output=True, text=True, timeout=120,
        ).stdout.split("\0")
        self.files = frozenset(p for p in listed if p and (root / p).is_file())
        self.dirs = frozenset(
            parent.as_posix() for p in self.files for parent in Path(p).parents
            if parent != Path(".")
        )
        self.moves = MOVES

    def read(self, path: str) -> str:
        return (self.root / path).read_text(encoding="utf-8-sig")


def main() -> int:
    data = json.loads((ROOT / "hermes_cli/data/plugin_api.json").read_text(encoding="utf-8-sig"))
    resolver = Resolver(Worktree(ROOT))
    seen = set()
    errors = []
    for group in data["groups"]:
        if not isinstance(group.get("source"), str) or not group["source"].strip():
            errors.append("API group has no source")
        for entry in group["entries"]:
            if not isinstance(entry, str) or not _ENTRY.fullmatch(entry):
                errors.append(f"invalid API entry: {entry!r}")
                continue
            if entry in seen:
                errors.append(f"duplicate API entry: {entry}")
            seen.add(entry)
            module, _, name = entry.partition(":")
            if not resolver.resolves(module, name):
                errors.append(f"unresolved API entry: {entry}")
    docs_status = check_docs()
    for error in errors:
        print(error, file=sys.stderr)
    print(f"Public plugin API: {len(seen)} entries, {len(errors)} errors; "
          f"documentation {'stale' if docs_status else 'current'}")
    return int(bool(errors) or bool(docs_status))


if __name__ == "__main__":
    raise SystemExit(main())
