"""Which checkouts and files an old work item names, for whoever still reads it."""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, cast

from harness_core.errors import HarnessError

type Row = dict[str, Any]
type Scope = dict[str, list[dict[str, str]]]


def decode(raw: str) -> Scope:
    """An old row with no column has no saved binding. Corrupt bindings are never empty scope."""
    try:
        data: object = json.loads(raw)
    except ValueError:
        raise HarnessError("parity_scope_unknown") from None
    if not isinstance(data, dict):
        raise HarnessError("parity_scope_unknown")
    for repo, entries in cast(Row, data).items():
        if not repo or not isinstance(entries, list) or not entries:
            raise HarnessError("parity_scope_unknown")
        for entry in cast(list[object], entries):
            if not isinstance(entry, dict):
                raise HarnessError("parity_scope_unknown")
            source = cast(Row, entry)
            if (
                source.keys() != {"checkout", "branch", "commit"}
                or not all(isinstance(value, str) for value in source.values())
                or not Path(source["checkout"]).is_absolute()
                or ".." in Path(source["checkout"]).parts
                or (
                    source["commit"]
                    and not re.fullmatch(r"[a-f0-9]{40}|[a-f0-9]{64}", source["commit"])
                )
            ):
                raise HarnessError("parity_scope_unknown")
    return cast(Scope, data)


def grouped(
    ws: Path, repos: Mapping[str, Path], files: Sequence[str]
) -> dict[str, set[str]]:
    """The files by the repository of `repos` that is nearest above them, or by "".

    Whole folder names are compared: a claim for 'api' never includes 'api-old'.
    """
    by_path = {path: name for name, path in repos.items()}
    grouped: dict[str, set[str]] = {}
    for raw in files:
        rel = Path(raw)
        if rel.is_absolute() or ".." in rel.parts or not raw or "\x00" in raw:
            raise HarnessError("parity_scope_unknown")
        full = ws / rel
        owner = next((p for p in (full, *full.parents) if p in by_path), ws)
        grouped.setdefault(by_path.get(owner, ""), set()).add(
            full.relative_to(owner).as_posix()
        )
    return grouped


# About a rebase, which makes all that lies above the commit it names.
REBASED = re.compile(r"^(?:rebase|pull)\b.*\(finish\): \S+ onto ([0-9a-f]+)$")
