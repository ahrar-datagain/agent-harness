"""Cheap migration candidates. Source signals cannot certify rendered behavior."""

import os
import re
import stat
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from harness_core.decisions.model import Fact, require

from . import EXTENSIONS, SCRIPTS
from .model import text

OMIT = {
    ".git",
    ".next",
    "out",
    "vendor",
    "__pycache__",
    "node_modules",
    "coverage",
    "dist",
    ".venv",
    "build",
}
TAG = re.compile(r"<([a-zA-Z][\w.-]*)(?=[\s/>])")


@dataclass(frozen=True)
class Pattern(Fact):
    component: str
    status: Literal["approved", "legacy", "deprecated", "specialized"]
    direction: str

    def validate(self) -> None:
        require(re.fullmatch(r"[a-zA-Z][\w.-]*", self.component) is not None)
        text(self.direction)


@dataclass(frozen=True)
class Patterns(Fact):
    schema: Literal["harness-ux-patterns/1"]
    patterns: tuple[Pattern, ...]

    def validate(self) -> None:
        require(len(self.patterns) == len({p.component for p in self.patterns}))


def inventory(
    root: Path, patterns: Patterns | None, include_paths: bool, *, scripts: bool = False
) -> dict[str, object]:
    require(root.is_dir() and not root.is_symlink())
    kinds = {p.component: p.status for p in patterns.patterns} if patterns else {}
    hits: Counter[str] = Counter()
    categories: Counter[str] = Counter()
    details: list[dict[str, object]] = []
    examined = unknown = links = 0
    extensions = EXTENSIONS | SCRIPTS if scripts else EXTENSIONS

    def failure(_: OSError) -> None:
        nonlocal unknown
        unknown += 1

    for folder, dirs, files, fd in os.fwalk(
        root, onerror=failure, follow_symlinks=False
    ):
        dirs[:] = sorted(set(dirs) - OMIT)
        for name in sorted(files):
            if Path(name).suffix.lower() not in extensions:
                continue
            if (Path(folder) / name).is_symlink():
                links += 1
                continue
            tags: set[str] = set()
            try:
                handle = os.open(
                    name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd
                )
                with os.fdopen(handle, "r", encoding="utf-8") as f:
                    if not stat.S_ISREG(os.fstat(handle).st_mode):
                        unknown += 1
                        continue
                    for line in f:
                        tags.update(TAG.findall(line))
            except OSError, UnicodeError:
                unknown += 1
                continue
            examined += 1
            findings: set[str] = set()
            for tag in tags:
                if tag in kinds:
                    hits[tag] += 1
                    findings.add(kinds[tag])
                elif tag.lower() in {
                    "button",
                    "table",
                    "dialog",
                    "form",
                    "select",
                    "input",
                    "textarea",
                } or tag.endswith(("Grid", "Table", "Dialog", "Menu")):
                    findings.add("unclassified")
            categories.update(findings)
            if include_paths and findings:
                details.append(
                    {
                        "file": str((Path(folder) / name).relative_to(root)),
                        "signals": sorted(findings),
                        "patterns": sorted(k for k in tags if k in kinds),
                    }
                )
    result: dict[str, object] = {
        "stage": "inventory",
        "status": "incomplete" if unknown or not examined else "advisory",
        "examined": examined,
        "unreadable": unknown,
        "skipped_links": links,
        "files_by_signal": dict(categories),
        "pattern_files": [hits[p.component] for p in patterns.patterns]
        if patterns
        else [],
    }
    if include_paths:
        result["files"] = details
        if patterns:
            result["directions"] = [rule.to_dict() for rule in patterns.patterns]
    return result
