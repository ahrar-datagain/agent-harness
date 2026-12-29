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


def hits(
    ruleset: leak.Ruleset, rel: str, data: bytes, note: notes.Note
) -> list[leak.Hit]:
    from harness_core import leak

    named = rel.encode("utf-8", "surrogateescape") + b"\n"
    shown = f"\n{note.name}\n{note.description}\n{note.heading}"
    return list(
        leak.scan_text(ruleset, named + data + shown.encode(), path="note").hits
    )


def named(ruleset: leak.Ruleset, text: str) -> bool:
    from harness_core import leak

    return bool(leak.scan_text(ruleset, text, path="note").hits)


class Screen:
    def __init__(self, config: paths.HarnessPaths) -> None:
        self._config = config
        self.no_list = False

    @functools.cached_property
    def _rules(self) -> leak.Ruleset | None:
        return rules(self._config)

    def passes(self, rel: str, data: bytes, note: notes.Note) -> bool:
        if self._rules is None:
            self.no_list = True
            return False
        return not hits(self._rules, rel, data, note)

    def says(self, text: str) -> bool:
        if self._rules is None or notes.credential_lines(text):
            return False
        return not named(self._rules, text)


class Vouched:
    no_list = False

    def __init__(self, origin: stores.Origin) -> None:
        self._vouched = origin.vouched

    def passes(self, rel: str, data: bytes, note: notes.Note) -> bool:
        return (rel, hashlib.sha256(data).hexdigest()) in self._vouched

    def says(self, text: str) -> bool:
        return True


def screen(config: paths.HarnessPaths, store: stores.Store) -> Screen | Vouched:
    return Vouched(store.origin) if store.origin else Screen(config)


def line(text: str) -> str:
    return NOT_PRINTED if notes.credential_lines(text) else notes.plain(text)


def values[T](item: T) -> T:
    if isinstance(item, str):
        return cast(T, line(item))
    if isinstance(item, Mapping):
        found = cast(Mapping[str, Any], item)
        return cast(T, {key: values(value) for key, value in found.items()})
    if isinstance(item, Sequence):
        return cast(T, [values(value) for value in cast(Sequence[Any], item)])
    return item
