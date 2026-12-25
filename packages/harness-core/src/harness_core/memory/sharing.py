"""What may leave the harness: a machine-wide note only as a whole, and a finished line only without a credential.

Machine-wide notes go to every caller in every project, so the gate is the same when a note is written and each time it is
returned, against the private list as it is at that moment. A workspace that allows private names in its own files
(``[leak] private_names = "allow"``) does not widen it. Without a private list nothing can be vouched for, so nothing is
machine-wide.

On other machines there is only a copy of what has passed, and no list. There the word of the machine that has the list
counts, for exactly the notes that it has seen (`Vouched`).
"""

import functools
import hashlib
from collections.abc import Mapping, Sequence
from typing import TYPE_CHECKING, Any, Final, cast

from harness_core import paths
from harness_core.memory import notes, stores

if TYPE_CHECKING:
    from harness_core import leak

NOT_PRINTED: Final = "[not shown: it matches a credential pattern]"


def rules(config: paths.HarnessPaths) -> leak.Ruleset | None:
    """The scan every machine-wide note must pass, or ``None`` when there is no private list to screen with. A
    list that exists but cannot be read is an error, never an empty list."""
    from harness_core import leak

    try:
        private = leak.Denylist.load(config.leak_denylist)
    except leak.LeakError as exc:
        if exc.code != "leak_denylist_missing":
            raise
        return None
    if private.literal_count + private.regex_count == 0:
        return None
    return leak.Ruleset.local(private)


def hits(ruleset: leak.Ruleset, rel: str, data: bytes) -> list[leak.Hit]:
    """Findings in a note and in its file name. Line 1 is the name; the note's own lines follow from 2."""
    from harness_core import leak

    named = rel.encode("utf-8", "surrogateescape") + b"\n"
    return list(leak.scan_text(ruleset, named + data, path="note").hits)


class Screen:
    """Which machine-wide notes may be given now. The private list is read once, and only if there is a note to screen."""

    def __init__(self, config: paths.HarnessPaths) -> None:
        self._config = config
        self.no_list = False

    @functools.cached_property
    def _rules(self) -> leak.Ruleset | None:
        return rules(self._config)

    def passes(self, rel: str, data: bytes, note: notes.Note) -> bool:
        """The file as it stands, and its name and description as they are shown: a quoted value can say with an escape
        what its line does not."""
        if self._rules is None:
            self.no_list = True
            return False
        shown = f"\n{note.name}\n{note.description}\n{note.heading}"
        return not hits(self._rules, rel, data + shown.encode())


class Vouched:
    """Which notes of a copy may be given: those that the machine which keeps them has screened, as they were then. It has
    the private list, and nobody needs one here."""

    no_list = False

    def __init__(self, config: paths.HarnessPaths) -> None:
        self._config = config
        self._before = self._said()

    def _said(self) -> set[tuple[str, str]]:
        said = stores.copied(self._config)
        return {
            (rel, sha)
            for key in ("notes", "before")
            for rel, sha in cast(dict[str, str], said.get(key, {})).items()
        }

    @functools.cached_property
    def _now(self) -> set[tuple[str, str]]:
        """Read when all notes have been. A visit can have come in between."""
        return self._before | self._said()

    def passes(self, rel: str, data: bytes, note: notes.Note) -> bool:
        return (rel, hashlib.sha256(data).hexdigest()) in self._now


def screen(config: paths.HarnessPaths, store: stores.Store) -> Screen | Vouched:
    """What decides about each note of a machine-wide store."""
    return Vouched(config) if store.origin else Screen(config)


def line(text: str) -> str:
    """The last look at a line before it is printed. It can say, put together, what none of its parts says."""
    return NOT_PRINTED if notes.credential_lines(text) else notes.plain(text)


def values[T](item: T) -> T:
    """The same for every text in a document that is printed as JSON."""
    if isinstance(item, str):
        return cast(T, line(item))
    if isinstance(item, Mapping):
        found = cast(Mapping[str, Any], item)
        return cast(T, {key: values(value) for key, value in found.items()})
    if isinstance(item, Sequence):
        return cast(T, [values(value) for value in cast(Sequence[Any], item)])
    return item
