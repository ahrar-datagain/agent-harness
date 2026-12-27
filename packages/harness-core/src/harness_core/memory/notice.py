"""What a session hears about notes at its start, and what `harness doctor` says about them.

Both speak wherever there are notes for this caller, and are silent everywhere else. They list the folder and open no note.
Nothing here changes a note, an index file or what a command exits with.
"""

import os
import time
from collections.abc import Callable, Sequence
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Final

from harness_core import history_state, paths, radar, workspace_policy
from harness_core.errors import HarnessError, render
from harness_core.memory import folders, notes, stores

HINT: Final = "Known here: {count} dated notes (`harness memory find` with five to ten related words){said}. Ask before you ask your user."  # fmt: skip
SAID: Final = " and all that was said (`harness history find`)"
"""Where a start had this line, agents looked there five times as often within ten steps as where it had none."""
_LONG_S: Final = 86_400
"""Nobody has to look after a machine that was not asked for some hours: a laptop is often away."""
WARN_SHARE: Final = 0.8
"""An index file or a note is worth a warning from this share of its limit on."""


def hint(config: paths.HarnessPaths, workspace: Path, warns: bool = True) -> str:
    """The one line of a session's start and of a handoff, or nothing. It holds nothing from a note. A policy table that is
    not valid is said here if it `warns`, and stops neither of the two."""
    try:
        mine = given(config, workspace, stores.caller())
        # Every session waits for this. It counts names and shows none, so the quick look at them is enough.
        counts = [
            (store.origin, len(_listing(store, notes.credential_word).notes))
            for store in mine
        ]
    except HarnessError as exc:
        if warns and exc.code.startswith("workspace_policy"):
            return "Notes warning · " + render(exc)
        return ""  # `find` says what is wrong, to whoever asks
    except OSError:
        return ""
    if not (count := sum(number for _, number in counts)):
        return ""
    said = ""
    with suppress(HarnessError):
        if history_state.settings().may_read():
            said = SAID
    return HINT.format(count=f"{count:,}", said=said)


def given(
    config: paths.HarnessPaths, workspace: Path, provider: str
) -> list[stores.Store]:
    """The folders of notes that are there and that this caller gets, the machine-wide ones too."""
    found = [
        *stores.project_stores(config, workspace),
        stores.machine_store(config),
        stores.copy_store(config),
    ]
    return [s for s in found if s.present and stores.may_read(s, provider)]


def _listing(
    store: stores.Store, closed: Callable[[str], bool] = notes.credential_named
) -> folders.Listing:
    with folders.opened(store) as top:
        return folders.listing(top, closed)


@dataclass(frozen=True)
class IndexFile:
    bytes: int
    lines: int

    @property
    def share(self) -> float:
        """How much of what a session loads at its start this file takes."""
        return max(
            self.bytes / notes.INDEX_BUDGET_BYTES, self.lines / notes.INDEX_BUDGET_LINES
        )


def index_file(store: stores.Store) -> IndexFile | None:
    """The size of the index somebody keeps by hand: the next thing to break when nobody is looking."""
    with folders.opened(store) as top:
        try:
            most = store.rules.max_note_bytes
            file = folders.read(top, notes.INDEX_NAME, most=most)
        except OSError:
            return None
    return IndexFile(file.info.st_size, file.data.count(b"\n")) if file else None


@dataclass(frozen=True)
class Health:
    good: bool
    message: str
    next: str = ""


@radar.one_look()
def health(config: paths.HarnessPaths, workspace: Path, provider: str) -> Health | None:
    """One row for `harness doctor`, or ``None`` where there is nothing to say to this caller."""
    unclear = [
        store
        for store in stores.project_stores(config, workspace)
        if store.unclear and os.path.lexists(store.folder)
    ]
    mine = given(config, workspace, provider)
    count = 0
    problems: list[tuple[str, str]] = [
        (
            f"Nobody gets the notes in {store.folder}: {store.why}.",
            f"Look at {workspace_policy.shown(store.doubt)}."
            if store.doubt
            else "Run harness memory status.",
        )
        for store in unclear
    ]
    if (
        (origin := stores.copy_store(config).origin)
        and origin.why
        and time.time() - origin.at > _LONG_S
    ):
        problems.append((f"{origin.behind}.", "Run harness memory status."))
    for store in mine:
        seen = _listing(store)
        count += len(seen.notes)
        if seen.unreadable:
            problems.append(
                (
                    f"{seen.unreadable} folder(s) in {store.folder} cannot be opened.",
                    "Give this user the right to open them.",
                )
            )
        problems += _index_problem(store)
    if not count and not problems:
        return None
    said = f"Notes: {count:,} in {len(mine)} folder{'s' if len(mine) != 1 else ''}."
    return Health(
        not problems,
        " ".join([said, *(message for message, _ in problems)]),
        " ".join(dict.fromkeys(todo for _, todo in problems)),
    )


def _index_problem(store: stores.Store) -> Sequence[tuple[str, str]]:
    file = index_file(store)
    if file is None or file.share < WARN_SHARE:
        return ()
    path = store.folder / notes.INDEX_NAME
    return (
        (
            f"The index kept by hand is at {file.share:.0%} of what a session loads: {path}.",
            "Put what no note says into notes (harness memory add), then shorten the index.",
        ),
    )
