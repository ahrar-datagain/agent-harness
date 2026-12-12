"""Verify the shipped release using an independently derived inventory."""

import hashlib
from collections.abc import Collection
from dataclasses import replace
from pathlib import Path

from harness_core import leak
from harness_core.errors import HarnessError

from . import content, tree
from .budgets import Budgets
from .manifest import Manifest, build_manifest, decode


def validate(
    release_root: Path,
    *,
    harness_version: str,
    ruleset: leak.Ruleset,
    tool_names: Collection[str] = (),
    budgets: Budgets | None = None,
) -> Manifest:
    if ruleset.classes != leak.STRICT or not ruleset.has_denylist:
        raise HarnessError("skill_ruleset_invalid")
    root = release_root / "skills"
    limits = budgets or Budgets.load()
    data = build_manifest(release_root, harness_version=harness_version)
    manifest = decode(data)
    try:
        if tree.read(root / "manifest.json") != data:
            raise HarnessError("skill_manifest_mismatch")
    except OSError:
        raise HarnessError("skill_manifest_missing") from None
    paths = [
        f"{name}/{row.path}" for name, rows in manifest.skills.items() for row in rows
    ]
    scan = leak.scan_tree(ruleset, root, paths=["manifest.json", *paths])
    if not scan.ok or not leak.scan_text(ruleset, data).ok:
        raise HarnessError("skill_leak", detail={"hits": len(scan.hits)})
    warnings: list[str] = []
    notes = list(scan.notes)
    extra = frozenset(tool_names)
    try:
        for index, (name, rows) in enumerate(manifest.skills.items()):
            files = {row.path for row in rows}
            entry = tree.read(root / name / "SKILL.md")
            for field, (size, limit) in limits.check(
                sum(row.bytes for row in rows), entry
            ).items():
                warnings.append(field)
                notes.append(
                    f"skill_budget_warning skill={index} field={field} measured={size} limit={limit}"
                )
            description = content.frontmatter(entry.decode("utf-8"), name)
            content.check_text("SKILL.md", description, files, extra)
            for pos, row in enumerate(rows):
                body = (
                    entry
                    if row.path == "SKILL.md"
                    else tree.read(root / name / row.path)
                )
                if hashlib.sha256(body).hexdigest() != row.sha256:
                    raise HarnessError("skill_tree_changed")
                try:
                    content.check_text(row.path, body.decode("utf-8"), files, extra)
                except HarnessError as failure:
                    raise HarnessError(
                        failure.code, detail={"skill": index, "file": pos}
                    ) from None
        if data != tree.read(root / "manifest.json") or data != build_manifest(
            release_root, harness_version=harness_version
        ):
            raise HarnessError("skill_tree_changed")
    except OSError, UnicodeError:
        raise HarnessError("skill_tree_unreadable") from None
    return replace(manifest, warnings=tuple(warnings), notes=tuple(notes))
