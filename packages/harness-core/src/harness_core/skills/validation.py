"""Check every readable file and retain the strict release API."""

import hashlib
from collections.abc import Collection, Mapping
from dataclasses import dataclass, replace
from pathlib import Path

from harness_core import leak
from harness_core.errors import HarnessError
from harness_core.leak.scan import Scanner

from . import content, header, manifest, tree
from .budgets import Budgets

_TEXT_ADVICE = ("skill_tool_reference", "skill_link_placeholder")


@dataclass(frozen=True)
class Problem:
    path: str
    code: str
    line: int = 0
    field: str = ""
    rule: str = ""
    reason: str = ""
    more: int = 0
    detail: Mapping[str, object] | None = None


@dataclass(frozen=True)
class Review:
    problems: list[Problem]
    release: manifest.Manifest | None
    notes: list[str]
    advice: list[Problem]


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
    directories: dict[str, set[str]] = {}
    inventory: dict[str, tuple[manifest.Entry, ...]] = {}
    for name, mode in manifest.contents(release_root, checkout=True).items():
        try:
            manifest.folder_name(name, mode)
            nested_git: list[str] = []
            directories[name] = set()
            rows = manifest.entries(
                root / name, nested_git=nested_git, folders=directories[name]
            )
            for path in sorted(nested_git):
                problems.append(Problem(f"{name}/{path}", "skill_nested_git"))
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
    advice: list[Problem] = []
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
                    sizes = limits.check(sum(r.bytes for r in rows), body)
                    reached = [key for key, (n, limit) in sizes.items() if n >= limit]
                    if reached:
                        warnings.extend(reached)
                        advice.append(
                            Problem(
                                path,
                                "skill_over_budget",
                                reason="entry"
                                if any(k != "total_bytes" for k in reached)
                                else "tree",
                            )
                        )
                except HarnessError as exc:
                    problems.append(Problem(path, exc.code, detail=exc.detail))
                description, source, issues = content.frontmatter(text, name)
                lines = text.replace("\r\n", "\n").split("\n")
                if description:
                    # Keep physical line numbers for wrapped or folded values.
                    raw = "\n".join(lines[i].lstrip() for i in source)
                    value = raw if len(source) > 1 and "\\" not in raw else description
                    issues.extend(
                        content.TextIssue(item.code, source.start + item.line)
                        for item in content.check_text(
                            row.path, value, files, extra, folders=directories[name]
                        )
                    )
                end = header.closing_marker(lines)
                if end is not None:
                    text = "\n" * (end + 1) + "\n".join(lines[end + 1 :])
            issues.extend(
                content.check_text(
                    row.path, text, files, extra, folders=directories[name]
                )
            )
            for code in _TEXT_ADVICE:
                occurrences = [item.line for item in issues if item.code == code]
                if occurrences:
                    advice.append(
                        Problem(path, code, min(occurrences), more=len(occurrences) - 1)
                    )
            for issue in dict.fromkeys(issues):
                if issue.code in _TEXT_ADVICE:
                    continue
                problems.append(
                    Problem(
                        path,
                        issue.code,
                        issue.line,
                        issue.field,
                        reason=issue.reason,
                        detail={"skill": index, "file": pos},
                    )
                )

    if problems or expected is None:
        return Review(problems, None, notes, advice)
    try:
        if data != tree.read(root / "manifest.json") or data != manifest.build_manifest(
            release_root, harness_version=harness_version
        ):
            raise HarnessError("skill_tree_changed")
    except OSError:
        raise HarnessError("skill_tree_unreadable") from None
    recorded = tuple(
        f"{item.code} file={scanner.display(item.path)} line={item.line} more={item.more}"
        for item in advice
    )
    return Review(
        [],
        replace(expected, warnings=tuple(warnings), notes=(*notes, *recorded)),
        notes,
        advice,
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
