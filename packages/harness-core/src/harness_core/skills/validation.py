"""Check every readable file and retain the strict release API."""

import hashlib
from collections.abc import Collection, Mapping
from dataclasses import dataclass, replace
from pathlib import Path

from harness_core import leak
from harness_core.errors import HarnessError
from harness_core.leak.scan import Scanner

from . import content, manifest, tree
from .budgets import Budgets


@dataclass(frozen=True)
class Problem:
    path: str
    code: str
    line: int = 0
    field: str = ""
    rule: str = ""
    detail: Mapping[str, object] | None = None


@dataclass(frozen=True)
class Review:
    problems: list[Problem]
    release: manifest.Manifest | None
    notes: list[str]


def review(
    release_root: Path,
    *,
    harness_version: str,
    ruleset: leak.Ruleset,
    tool_names: Collection[str] = (),
    budgets: Budgets | None = None,
) -> Review:
    """Return all diagnostics. Only a wholly verified release can supply a pin."""
    if ruleset.classes != leak.STRICT or not ruleset.has_denylist:
        raise HarnessError("skill_ruleset_invalid")
    root = release_root / "skills"
    limits = budgets or Budgets.load()
    problems: list[Problem] = []
    inventory: dict[str, tuple[manifest.Entry, ...]] = {}
    for name, mode in manifest.contents(release_root, checkout=True).items():
        try:
            manifest.folder_name(name, mode)
            rows = manifest.entries(root / name)
        except (HarnessError, OSError) as exc:
            code = (
                exc.code if isinstance(exc, HarnessError) else "skill_tree_unreadable"
            )
            problems.append(Problem(name, code))
            continue
        inventory[name] = rows
        if not any(row.path == "SKILL.md" and row.bytes for row in rows):
            problems.append(Problem(f"{name}/SKILL.md", "skill_manifest_invalid"))

    data = manifest.encode(harness_version, inventory)
    expected = None
    if not problems:
        try:
            expected = manifest.decode(data)
        except HarnessError as exc:
            problems.append(Problem("manifest.json", exc.code))
    paths = [f"{name}/{row.path}" for name, rows in inventory.items() for row in rows]
    try:
        actual = tree.read(root / "manifest.json")
        paths.append("manifest.json")
        if expected and actual != data:
            problems.append(Problem("manifest.json", "skill_manifest_mismatch"))
    except OSError:
        problems.append(Problem("manifest.json", "skill_manifest_missing"))
    except HarnessError as exc:
        problems.append(Problem("manifest.json", exc.code))

    scan = leak.scan_tree(ruleset, root, paths=paths)
    hits = set(scan.hits)
    hits.update(leak.scan_text(ruleset, data, path="manifest.json").hits)
    binary = {hit.path for hit in hits if hit.pattern_id == "binary.not_allowed"}
    scanner = Scanner(ruleset)
    for path in sorted(binary):
        problems.append(Problem(path, "skill_binary"))
    for hit in sorted(hits, key=lambda h: (h.path, h.line, h.col, h.pattern_id)):
        if hit.pattern_id == "binary.not_allowed":
            continue
        problems.append(
            Problem(
                hit.path,
                "skill_leak",
                hit.line,
                rule=hit.pattern_id,
                detail={"hits": len(hits)},
            )
        )

    warnings: list[str] = []
    notes = list(scan.notes)
    extra = frozenset(tool_names)
    for index, (name, rows) in enumerate(inventory.items()):
        files = {row.path for row in rows}
        for pos, row in enumerate(rows):
            path = f"{name}/{row.path}"
            try:
                body = tree.read(root / path)
                if hashlib.sha256(body).hexdigest() != row.sha256:
                    raise HarnessError("skill_tree_changed")
                text = body.decode("utf-8")
            except UnicodeError:
                if scanner.display(path) not in binary:
                    problems.append(Problem(path, "skill_binary"))
                continue
            except (OSError, HarnessError) as exc:
                code = (
                    exc.code
                    if isinstance(exc, HarnessError)
                    else "skill_tree_unreadable"
                )
                problems.append(Problem(path, code))
                continue
            if not row.path.casefold().endswith((".md", ".markdown")):
                continue
            issues: list[content.TextIssue] = []
            if row.path == "SKILL.md":
                try:
                    near = limits.check(sum(r.bytes for r in rows), body)
                    for field, (size, limit) in near.items():
                        warnings.append(field)
                        notes.append(
                            f"skill_budget_warning skill={index} field={field} measured={size} limit={limit}"
                        )
                except HarnessError as exc:
                    problems.append(Problem(path, exc.code, detail=exc.detail))
                description, number, issues = content.frontmatter(text, name)
                if description:
                    issues.extend(
                        content.TextIssue(item.code, number)
                        for item in content.check_text(
                            row.path, description, files, extra
                        )
                    )
            issues.extend(content.check_text(row.path, text, files, extra))
            for issue in dict.fromkeys(issues):
                problems.append(
                    Problem(
                        path,
                        issue.code,
                        issue.line,
                        issue.field,
                        detail={"skill": index, "file": pos},
                    )
                )

    if problems or expected is None:
        return Review(problems, None, notes)
    try:
        if data != tree.read(root / "manifest.json") or data != manifest.build_manifest(
            release_root, harness_version=harness_version
        ):
            raise HarnessError("skill_tree_changed")
    except OSError:
        raise HarnessError("skill_tree_unreadable") from None
    return Review(
        [], replace(expected, warnings=tuple(warnings), notes=tuple(notes)), notes
    )


def validate(
    release_root: Path,
    *,
    harness_version: str,
    ruleset: leak.Ruleset,
    tool_names: Collection[str] = (),
    budgets: Budgets | None = None,
) -> manifest.Manifest:
    try:
        result = review(
            release_root,
            harness_version=harness_version,
            ruleset=ruleset,
            tool_names=tool_names,
            budgets=budgets,
        )
    except OSError:
        raise HarnessError("skill_tree_unreadable") from None
    if result.release is None:
        first = result.problems[0]
        raise HarnessError(first.code, detail=first.detail)
    return result.release
