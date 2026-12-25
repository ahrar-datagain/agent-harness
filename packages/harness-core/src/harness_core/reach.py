"""Where else a change may have to hold: the places most like those that a piece of work has changed.

A rule is written at the doors that somebody thought of. The one that was forgotten is mostly a relative of a changed one:
it handles the same rare things and lacks what is new there. So this looks for relatives, by the names in the code.

A place is a function, a method, a class without its methods, or a value at the top of a file. Everything is read from
commits and nothing from the checkout. Git is asked the same few questions, whatever the size of the change.

How good it is, was measured on repairs that had to be made after somebody read a piece (docs/reach.md). It is a search
for likeness and proves nothing. So whoever shows a list says as well what it cannot see (`UNSEEN`)."""

import math
import os
import re
from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path
from typing import Final, NamedTuple

from harness_core import calm_git
from harness_core.errors import HarnessError

type Key = tuple[str, str]
"""A place: its file and its name."""

SHOWN: Final = 20
"""So many places are shown first. The measured figures are for this number."""
MANY: Final = 100
"""A piece that has changed more places than this is hardly one piece, and what is like all of it says little."""
UNSEEN: Final = (
    "what is in a text of its own (SQL, templates, settings), in another repository or in other languages",
    "a place that has no rare name in common with the changed ones, such as a table that nobody thought of",
    "what two answers tell together, and what is wrong inside a place that you have changed yourself",
)

_CODE: Final = frozenset("py pyi ts tsx mts cts js jsx mjs cjs".split())
_TEST: Final = re.compile(
    r"(?:^|/)(?:tests?|__tests__|__mocks__|e2e|fixtures|node_modules|vendor|dist|build)/"
    r"|(?:^|/)(?:test_[^/]*|conftest)\.pyi?$|_test\.py$|\.(?:test|spec|stories|d|min|generated)\.[cm]?[jt]sx?$"
)
LARGEST: Final = 2_000_000
"""A larger file is data or was made by a program."""

_NAME: Final = re.compile(r"[A-Za-z_$][\w$]{3,}")
_CALL: Final = re.compile(r"([A-Za-z_$][\w$]{3,})\(")
_PYTHON: Final = re.compile(r"( *)(?:async +def|def|class) +(\w+)")
_SCRIPT: Final = re.compile(
    r"(?:export +)?(?:default +)?(?:declare +)?(?:abstract +)?(?:async +)?"
    r"(?:function\*?|class|interface|type|enum|const|let|var|namespace) +([A-Za-z_$][\w$]*)"
)
_VALUE: Final = re.compile(r"([A-Za-z_]\w*) *(?::[^=]+)?=(?!=)")
_LONG_TEXT: Final = re.compile(r'"""[\s\S]*?"""|\'\'\'[\s\S]*?\'\'\'')
_REMARK: Final = re.compile(r"#[^\n\"']*$", re.M)
_LONG_REMARK: Final = re.compile(r"/\*[\s\S]*?\*/")
_SHORT_REMARK: Final = re.compile(r"(?<![:\"'])//[^\n\"'`]*$", re.M)
_TEXT: Final = re.compile(r'"(?:[^"\\\n]|\\.)*"|\'(?:[^\'\\\n]|\\.)*\'')
_LIKE_CODE: Final = re.compile(r"[A-Za-z_$][\w$]*(?:_|[a-z][A-Z])[\w$]*")
_HUNK: Final = re.compile(rb"@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@")

# A name in more places than this says nothing about what a place is for. These and the weights below were chosen on one half
# of the measured repairs, and the figures come from the other half. Whoever changes one of them measures again.
_RARE: Final = 40
_USUAL: Final = 150
_CALLED: Final = 60
_RELATIVES: Final = 25
_WEIGHTS: Final = {"relative": 1.0, "rare": 1.0, "lines": 1.0, "calls": 0.5}
_SAME_FILE: Final = 0.3


class Place(NamedTuple):
    path: str
    name: str
    line: int
    names: frozenset[str]


class Found(NamedTuple):
    """A place that was not changed. `shares` are the rarest names that it has in common with a changed one, `like` is that
    one, and `lacks` is what is new in several changed places and not here."""

    path: str
    name: str
    line: int
    like: str
    shares: tuple[str, ...]
    lacks: tuple[str, ...]


class Reach(NamedTuple):
    base: str
    tip: str
    commits: int
    changed: list[Place]
    places: int
    files: int
    new: list[tuple[str, int]]
    """Names that the change brings into places, with the number of places. The rule is probably one of them."""
    found: list[Found]
    """All that have something rare in common, the likeliest first."""


def is_code(path: str) -> bool:
    return path.rpartition(".")[2].lower() in _CODE and not _TEST.search(path)


def _words(found: re.Match[str]) -> str:
    """Of a sentence in a program only what looks like a name in the code, such as a table in a query."""
    said = found[0]
    if " " not in said and "\n" not in said:
        return said
    return f'"{" ".join(_LIKE_CODE.findall(said))}"' + "\n" * said.count("\n")


def _plain(path: str, text: str) -> str:
    """The text without remarks and sentences, each line where it was."""
    if path.endswith((".py", ".pyi")):
        text = _REMARK.sub("", _LONG_TEXT.sub(_words, text))
    else:
        text = _LONG_REMARK.sub(lambda found: "\n" * found[0].count("\n"), text)
        text = _SHORT_REMARK.sub("", text)
    return _TEXT.sub(_words, text)


def _starts(path: str, lines: Sequence[str]) -> list[tuple[int, str]]:
    """The first line of each place, counted from 1, and its name. Decorators belong to what stands below them. What
    belongs to no place, such as imports, has no name."""
    if not path.endswith((".py", ".pyi")):
        return [
            (n, named[1] if (named := _SCRIPT.match(line)) else "")
            for n, line in enumerate(lines, 1)
            if line and line[0] not in " \t)]}"
        ]
    found: list[tuple[int, str]] = []
    # The class around a method, and the first decorator of what comes next: its line and how far it is indented.
    inside, above, depth = "", 0, 0
    for n, line in enumerate(lines, 1):
        indent = len(line) - len(line.lstrip(" "))
        if indent > (4 if inside else 0) or indent not in (0, 4):
            continue
        # The rest of a decorator or of a value that goes over several lines.
        if not line.strip() or line[indent] in ")]}" or above and indent > depth:
            continue
        if line[indent] == "@":
            above, depth = above or n, indent
            inside = inside if indent else ""
            continue
        if named := _PYTHON.match(line):
            if not indent:
                inside = named[2] if line.startswith("class") else ""
            name = f"{inside}.{named[2]}" if indent else named[2]
            found.append((above or n, name))
        elif not indent:
            inside = ""
            value = _VALUE.match(line)
            found.append((n, value[1] if value else ""))
        above = 0
    return found


def places_in(path: str, text: str) -> list[tuple[Place, int]]:
    """Every place of a file, with its last line."""
    lines = _plain(path, text).split("\n")
    starts = _starts(path, lines)
    ends = [*(n - 1 for n, _ in starts[1:]), len(lines)][: len(starts)]
    return [
        (
            Place(
                path, name, n, frozenset(_NAME.findall("\n".join(lines[n - 1 : end])))
            ),
            end,
        )
        for (n, name), end in zip(starts, ends, strict=True)
        if name
    ]


def _commit(repo: Path, said: str) -> str:
    asked = ("rev-parse", "--verify", "--quiet", "--end-of-options", said + "^{commit}")
    if found := calm_git.look(repo, *asked, missing=True).decode().strip():
        return found
    raise HarnessError("reach_commit_unknown")


def _files(repo: Path, tip: str, only: Iterable[str] | None = None) -> dict[str, str]:
    """The text of each program file in this commit, or of `only` these."""
    listed: list[tuple[str, str]] = []
    some = () if only is None else ("--", *sorted(only))
    asked = "--literal-pathspecs", "ls-tree", "-r", "-l", "-z", tip, *some
    for row in calm_git.look(repo, *asked).split(b"\0"):
        said, _, name = row.partition(b"\t")
        path = os.fsdecode(name)
        if row and is_code(path):
            mode, _, blob, size = said.decode().split()
            if mode.startswith("100") and int(size) <= LARGEST:
                listed.append((path, blob))
    blobs = "".join(f"{blob}\n" for _, blob in listed).encode()
    raw = calm_git.look(repo, "cat-file", "--batch", data=blobs) if listed else b""
    texts: dict[str, str] = {}
    at = 0
    for path, _ in listed:
        head = raw.index(b"\n", at)
        size = int(raw[at:head].split()[2])
        texts[path] = raw[head + 1 : head + 1 + size].decode(errors="replace")
        at = head + size + 2
    return texts


class _Change(NamedTuple):
    lines: list[tuple[int, int]]
    """The first and the last changed line after the change. Where lines are only gone, it is the one before them."""
    calls: set[str]
    """What is called in the new lines."""
    names: set[str]


def _changes(repo: Path, base: str, tip: str) -> dict[str, _Change]:
    plain = ("-r", "-z", "--raw", "-p", "-U0", "--no-renames", "--no-color")
    raw = calm_git.look(repo, "diff-tree", *plain, base, tip)
    # First comes the list with exact names, then the patch in the same order.
    head, _, patch = raw.partition(b"\0\0")
    said = head.split(b"\0")
    # A file that became a link, or the other way round, is there twice in the patch: once gone and once new.
    paths = [
        os.fsdecode(name)
        for kind, name in zip(said[::2], said[1::2], strict=False)
        for _ in range(1 + kind.endswith(b"T"))
    ]
    parts = re.split(rb"^diff --git .*$", patch, flags=re.M)[1:]
    found: dict[str, _Change] = {}
    for path, part in zip(paths, parts, strict=True):
        if not is_code(path):
            continue
        at: list[tuple[int, int]] = []
        texts: dict[str, list[str]] = {"+": [], "-": []}
        for line in part.split(b"\n"):
            if hunk := _HUNK.match(line):
                first, count = int(hunk[1]), int(hunk[2] or 1)
                at.append((first, first + max(count, 1) - 1))
            elif at and line[:1] in (b"+", b"-"):
                texts[chr(line[0])].append(line[1:].decode(errors="replace"))
        if at:
            new, old = (_plain(path, "\n".join(texts[sign])) for sign in "+-")
            both = {*_NAME.findall(new), *_NAME.findall(old)}
            found[path] = _Change(at, {*_CALL.findall(new)}, both)
    return found


class _Names:
    """How rare each name is, and in which places it stands."""

    def __init__(self, places: Mapping[Key, Place]) -> None:
        self.places = places
        self.count = Counter(name for one in places.values() for name in one.names)
        # In a small project a name that stands in 40 places is not rare.
        self.most = max(len(places) // 20, 2)
        self.weight = {
            name: math.log(len(places) / count) for name, count in self.count.items()
        }
        self.at = defaultdict[str, list[Key]](list)
        for key, one in places.items():
            for name in one.names:
                if self.count[name] <= _USUAL:
                    self.at[name].append(key)

    def rare(self, names: Iterable[str], most: int) -> set[str]:
        most = min(most, self.most)
        return {name for name in names if 1 < self.count[name] <= most}

    def shared(self, names: Iterable[str], power: int = 1) -> dict[Key, float]:
        """How much of these names each place has."""
        found = defaultdict[Key, float](float)
        # Always in the same order, so that the same question has the same answer to the last digit.
        for name in sorted(names):
            for key in self.at[name]:
                found[key] += self.weight[name] ** power
        return found


def _ordered(
    names: _Names, changed: Sequence[Place], lines: Iterable[str]
) -> tuple[list[Key], dict[Key, Place]]:
    """The places that were not changed, the likeliest first, and to which changed one each is most like."""
    own = {(one.path, one.name) for one in changed}
    files = {one.path for one in changed}
    signs: dict[str, dict[Key, float]] = {
        "rare": names.shared(
            names.rare({n for one in changed for n in one.names}, _RARE)
        ),
        "lines": names.shared(names.rare(lines, _USUAL)),
        "calls": names.shared(
            names.rare({one.name.rpartition(".")[2] for one in changed}, _CALLED)
        ),
    }
    relative, like = defaultdict[Key, float](float), dict[Key, tuple[float, Place]]()
    for one in changed:
        near = {
            key: much / math.sqrt(len(names.places[key].names) + 30)
            for key, much in names.shared(names.rare(one.names, _USUAL), 2).items()
            if key not in own
        }
        closest = sorted(near, key=lambda key: (-near[key], key))[:_RELATIVES]
        for n, key in enumerate(closest):
            relative[key] += 1 / (3 + n)
        for key, much in near.items():
            if key not in like or much > like[key][0]:
                like[key] = much, one
    signs["relative"] = relative
    score = defaultdict[Key, float](float)
    for sign, found in signs.items():
        others = {key: much for key, much in found.items() if key not in own}
        most = max(others.values(), default=1)
        for key, much in others.items():
            score[key] += _WEIGHTS[sign] * much / most
    for key in score:
        score[key] += _SAME_FILE * (key[0] in files)
    order = sorted(score, key=lambda key: (-score[key], key))
    return order, {key: one for key, (_, one) in like.items()}


def _touched(
    texts: Mapping[str, str], changes: Mapping[str, _Change]
) -> dict[Key, Place]:
    """The places in which one of the changed lines lies. Of two with the same name in a file the second counts, as it does
    for Python."""
    return {
        (path, one.name): one
        for path, change in changes.items()
        for one, end in places_in(path, texts.get(path, ""))
        if any(one.line <= last and first <= end for first, last in change.lines)
    }


def _brought(
    names: _Names,
    changed: Mapping[Key, Place],
    before: Mapping[Key, Place],
    changes: Mapping[str, _Change],
) -> list[tuple[str, int]]:
    """What several changed places call now and did not name before, with the number of places. Only what the project itself
    defines and what is not in use everywhere: that is where a new rule is asked."""
    defined = {key[1].rpartition(".")[2] for key in names.places}
    calls = names.rare({n for one in changes.values() for n in one.calls}, _USUAL)
    calls &= defined
    places = Counter[str]()
    for key, one in changed.items():
        had = before[key].names if key in before else frozenset[str]()
        places.update(one.names & calls - had - {one.name.rpartition(".")[2]})
    several = [(name, n) for name, n in places.items() if n > 1]
    # Of those in as many places the rarest comes first.
    return sorted(several, key=lambda row: (-row[1], names.count[row[0]], row[0]))


def look(repo: Path, base: str, tip: str) -> Reach:
    """The places that are most like those changed between two commits. Only what lies above their common one counts."""
    tip = _commit(repo, tip)
    asked = calm_git.look(repo, "merge-base", _commit(repo, base), tip, missing=True)
    if not asked:
        raise HarnessError("reach_no_common_commit")
    base = asked.decode().strip()
    count = calm_git.look(repo, "rev-list", "--count", tip, "^" + base)
    changes = _changes(repo, base, tip)
    texts = _files(repo, tip) if changes else {}
    places = {
        (path, one.name): one
        for path, text in texts.items()
        for one, _ in places_in(path, text)
    }
    changed = _touched(texts, changes)
    old = _files(repo, base, changes) if changes else {}
    before = {
        (path, one.name): one
        for path, text in old.items()
        for one, _ in places_in(path, text)
    }
    names = _Names(places)
    own = list(changed.values())
    new = _brought(names, changed, before, changes)
    order, like = _ordered(names, own, {n for c in changes.values() for n in c.names})
    guards = [name for name, _ in new[:3]]

    def found(key: Key) -> Found:
        one, relative = places[key], like.get(key)
        both = names.rare(one.names & relative.names if relative else (), _USUAL)
        shares = sorted(both, key=lambda name: (names.count[name], name))[:4]
        return Found(
            *(one.path, one.name, one.line),
            relative.name if relative else "",
            tuple(shares),
            tuple(name for name in guards if name not in one.names),
        )

    return Reach(
        *(base, tip, int(count), own, len(places), len(texts), new),
        [found(key) for key in order],
    )
