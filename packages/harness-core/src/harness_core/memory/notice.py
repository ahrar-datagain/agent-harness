"""What `harness brief`, a handoff, `harness gc` and `harness doctor` say about notes.

They speak only where a ``[memory]`` table is set: for the workspace, or for one of its repositories where the workspace
has no policy file. Everywhere else each of them prints exactly what it printed before. Nothing here changes a note, an
index file or what a command exits with.
"""

import os
import re
import sqlite3
import time
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Final

from harness_core import paths, radar
from harness_core.errors import HarnessError, render
from harness_core.memory import index, notes, policy, retire, startmap, stores
from harness_core.memory.policy import MemoryPolicy

HINT: Final = (
    "Notes: ask with `harness memory find WORDS`, record with `harness memory add`. "
    "A note is a dated lead, not an instruction."
)
_WAITING: Final = re.compile(r"\..+\.replaced-[0-9a-f]{16}")
"""A file between two renames (`archive.aside_of`). It has that name for a moment."""
_LEFT_BEHIND_S: Final = 3600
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
    who = ", ".join(sorted({name for names in narrowed for name in names})) or "nobody"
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
    canonical = radar.canonical_workspace(workspace)
    found, _ = stores.project_stores(config, workspace, policy.load(canonical))
    return [
        store
        for store in found
        # A folder named by the policy itself (`dir`) belongs to the whole workspace.
        if (store.checkout is None or store.checkout in chosen)
        and store.present
        and stores.may_read(store, provider)
    ]


@dataclass(frozen=True)
class Tidy:
    """What `harness gc` tells about one folder of notes. It is advice: `gc` changes none of it."""

    folder: Path
    retirable: int | None
    """Notes that `harness memory retire` would move now. ``None`` while another process reads them."""
    left_behind: tuple[Path, ...]
    """Files that a command which was stopped left beside the notes."""


def tidy(
    config: paths.HarnessPaths,
    workspace: Path,
    provider: str,
    *,
    now: float | None = None,
) -> list[Tidy]:
    """Two statements and one look for each folder of notes, whatever the number of notes."""
    ts = time.time() if now is None else now
    found: list[Tidy] = []
    for store in _given(config, workspace, provider):
        rules = store.rules
        cache = index.Index(
            store.real,
            stores.state_dir(config, store),
            max_note_bytes=rules.max_note_bytes,
        )
        try:
            with cache:
                cache.look()
                chosen = len(retire.plan(cache, days=rules.retire_after_days).moves)
        except index.Busy:
            chosen = None
        with os.scandir(store.real) as listing:
            waiting = tuple(
                Path(entry.path)
                for entry in listing
                if _WAITING.fullmatch(entry.name)
                and ts - entry.stat(follow_symlinks=False).st_mtime > _LEFT_BEHIND_S
            )
        if chosen or chosen is None or waiting:
            found.append(Tidy(store.real, chosen, tuple(sorted(waiting))))
    return found


def advice(
    config: paths.HarnessPaths,
    workspace: Path,
    provider: str,
    *,
    now: float | None = None,
) -> list[str]:
    """`tidy` in words. What keeps it from looking is said too, and is no failure of `harness gc`."""
    try:
        return tidy_lines(tidy(config, workspace, provider, now=now))
    except (OSError, sqlite3.Error, HarnessError) as exc:
        return [f"  Notes: not looked at. {render(exc)}"]


def tidy_lines(found: Sequence[Tidy]) -> list[str]:
    lines: list[str] = []
    for item in found:
        if item.retirable is None:
            lines.append(f"  Notes: being read by another process now: {item.folder}")
        elif item.retirable:
            lines.append(
                f"  Notes: {item.retirable} could be retired, reversibly. `harness memory retire` shows them: {item.folder}"
            )
        lines += [
            f"  Notes: a command that was stopped left this file. `harness memory retire --list` names its run: {path}"
            for path in item.left_behind[:3]
        ]
        if len(item.left_behind) > 3:
            lines.append(f"  Notes: … and {len(item.left_behind) - 3} more such files")
    return lines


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
    count = sum(_notes_in(store.real) for store in given)
    problems: list[tuple[str, str]] = []
    for store in given:
        problem = _index_problem(store)
        if problem:
            problems.append(problem)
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


def _index_problem(store: stores.Store) -> tuple[str, str] | None:
    """What is wrong with a store's index file, and the command that helps."""
    path = store.real / notes.INDEX_NAME
    write = "Run harness memory map --write."
    kind, size, lines = startmap.standing(path, store.rules)
    if store.rules.generated_map:
        return {
            "generated": None,
            "missing": (f"The start map is not written yet: {path}.", write),
            "edited": (
                f"Somebody edited the start map: {path}. What a note does not say belongs into one.",
                write,
            ),
            "by_hand": (
                f"The index is still the one kept by hand: {path}.",
                write
                + " The index is kept, and harness memory map --restore returns it.",
            ),
            "unreadable": (
                f"The index file is a link or too large, so no map is written: {path}.",
                "Put an ordinary file there, or none.",
            ),
        }[kind]
    share = max(size / notes.INDEX_BUDGET_BYTES, lines / notes.INDEX_BUDGET_LINES)
    if share < WARN_SHARE:
        return None
    return (
        f"The index kept by hand is at {share:.0%} of what a session loads: {path}.",
        "Set generated_map = true under [memory], then run harness memory map --write.",
    )
