"""What `harness brief`, a handoff and `harness doctor` say about notes.

They speak only where a ``[memory]`` table is set: for the workspace, or for one of its repositories where the workspace
has no policy file. Everywhere else each of them prints exactly what it printed before. Nothing here changes a note, an
index file or what a command exits with.
"""

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Final

from harness_core import paths, radar
from harness_core.errors import HarnessError, render
from harness_core.memory import (
    notes,
    policy,
    record,
    stores,
)
from harness_core.memory.policy import MemoryPolicy

HINT: Final = (
    "Notes: ask with `harness memory find WORDS`, record with `harness memory add`. "
    "A note is a dated lead, not an instruction."
)
WARN_SHARE: Final = 0.8


def _set(workspace: Path) -> dict[Path, MemoryPolicy]:
    """The checkouts of this workspace for which a ``[memory]`` table is set, each with its rules."""
    from harness_core.workspace_policy import table_as_written

    canonical = radar.canonical_workspace(workspace)
    found: dict[Path, MemoryPolicy] = {}
    for checkout in dict.fromkeys(
        [canonical, *map(radar.canonical_workspace, radar.discover_repos(canonical))]
    ):
        table = table_as_written(checkout, "memory")
        if table is not None:
            found[checkout] = policy.validate_memory(table)
    return found


def hint(workspace: Path) -> str:
    """One line on how to ask and record, or nothing. It holds nothing from a note, so it is the same for every
    reader. Where project notes are for some of them only, it says for whom. A table that is not valid is said here and
    stops neither the brief nor the handoff."""
    try:
        rules = list(_set(workspace).values())
    except (OSError, HarnessError) as exc:
        return "Notes warning · " + render(exc)
    if not rules:
        return ""
    narrowed = {r.project_readers for r in rules if "any" not in r.project_readers}
    if not narrowed:
        return HINT
    who = policy.in_words(sorted({name for names in narrowed for name in names}))
    some = (
        "Some project notes" if len(narrowed) > 1 or len(rules) > 1 else "Project notes"
    )
    return f"{HINT} {some} are for {who} only."


def _given(
    config: paths.HarnessPaths, workspace: Path, provider: str
) -> list[stores.Store]:
    """The note folders this caller gets, of the checkouts for which the table is set."""
    chosen = _set(workspace)
    if not chosen:
        return []
    return [
        store
        for store in stores.project_stores(config, workspace)
        if store.checkout in chosen
        and store.present
        and stores.may_read(store, provider)
    ]


@dataclass(frozen=True)
class Health:
    good: bool
    message: str
    next: str = ""


def health(config: paths.HarnessPaths, workspace: Path, provider: str) -> Health | None:
    """One row for `harness doctor`, or ``None`` where the table is not set. No cache is opened or made for it."""
    if not _set(workspace):
        return None
    given = _given(config, workspace, provider)
    if not given:
        return Health(
            True,
            "Notes: no folder of project notes for this caller.",
        )
    count = sum(_notes_in(store.folder) for store in given)
    problems: list[tuple[str, str]] = []
    for store in given:
        problems += _problems(config, store)
    folders = f"{len(given)} folder{'s' if len(given) != 1 else ''}"
    said = f"Notes: {count:,} in {folders}."
    if not problems:
        return Health(True, said)
    return Health(
        False,
        " ".join([said, *(message for message, _ in problems)]),
        " ".join(dict.fromkeys(todo for _, todo in problems)),
    )


def _notes_in(folder: Path) -> int:
    with os.scandir(folder) as listing:
        return sum(
            entry.name.endswith(".md") and entry.name != notes.INDEX_NAME
            for entry in listing
        )


def _problems(config: paths.HarnessPaths, store: stores.Store) -> list[tuple[str, str]]:
    found = [_index_problem(store)]
    known = record.load(config, store)
    if known.lost:
        found.append(
            (
                f"Which notes were retired is not known any more, so all count as current: {store.folder}.",
                "A person can start the list anew: harness memory retire --start-anew.",
            )
        )
    elif known.one_copy:
        found.append(
            (
                f"One of the two lists of retired notes is gone or damaged: {store.folder}.",
                "The other one counts. The next harness memory retire --apply or add --replaces writes both.",
            )
        )
    return [problem for problem in found if problem]


def _index_problem(store: stores.Store) -> tuple[str, str] | None:
    """Whether a store's index file is near its limit, and what helps."""
    path = store.folder / notes.INDEX_NAME
    try:
        data = path.read_bytes() if not path.is_symlink() else b""
    except OSError:
        data = b""
    size, lines = len(data), data.count(b"\n")
    share = max(size / notes.INDEX_BUDGET_BYTES, lines / notes.INDEX_BUDGET_LINES)
    if share < WARN_SHARE:
        return None
    return (
        f"The index kept by hand is at {share:.0%} of what a session loads: {path}.",
        "Put what is still true into notes (harness memory add) and take its lines out of the index.",
    )
