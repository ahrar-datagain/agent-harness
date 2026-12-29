import os
import re
from collections import defaultdict
from collections.abc import Collection, Generator, Iterable, Mapping
from dataclasses import dataclass, field
from itertools import batched
from pathlib import Path
from typing import Final, NamedTuple

from harness_core import migration_map, own_changes, parity, reach, shared, who_has
from harness_core.leak.repository import lines

type At = tuple[str, str]
COMMIT: Final = re.compile(r"[0-9a-f]{7,64}")
_MENDS: Final = re.compile(
    r"^Mends:[ \t]+([0-9a-f]{8}\b(?:[ \t,]+[0-9a-f]{8}\b)*)", re.M
)
_BACK: Final = re.compile(r"^This reverts commits? ((?:[0-9a-f]{7,64}\b(?:,? and |, )?)+)", re.M)  # fmt: skip
_DAYS_S: Final = 60 * 86_400
_HEAD: Final = re.compile(
    r"^\s*(?:export (?:default )?)?(?:pub )?(?:async )?(?:class|def|func|fn|function|interface|struct|trait|module|enum)\b"
)
_MOST: Final = 0.9
_ENOUGH, _SHORT = 5, 11


class Version(NamedTuple):
    tip: str
    ref: str = ""


def version(repo: Path) -> Version:
    live = migration_map.settings_of(repo).get("live")
    names = [live] if live else ["origin/main", "origin/master"]
    refs = [parity.REMOTE + name for name in names]
    its = zip(who_has.commits_of(repo, refs), refs, strict=True)
    return next((Version(tip, ref) for tip, ref in its if tip), Version(""))


@dataclass
class File:
    path: str
    text: list[str]
    places: dict[str, list[tuple[int, int]]] = field(
        default_factory=lambda: defaultdict(list)
    )

    @classmethod
    def read(cls, path: str, text: str) -> File:
        one = cls(path, text.splitlines())
        if reach.is_program(path):
            for _, spans in reach.read(path, text).places:
                for a, b in spans:
                    head = next(
                        (
                            line
                            for line in one.text[a - 1 : b]
                            if not line.lstrip().startswith("@")
                        ),
                        "",
                    )
                    if name := own_changes.place_in(path, head):
                        one.places[name].append((a, b))
        else:
            heads = [
                (i, own_changes.place_in(path, s))
                for i, s in enumerate(one.text, 1)
                if _HEAD.match(s)
            ]
            for (i, name), end in zip(
                heads, [n - 1 for n, _ in heads[1:]] + [len(one.text)]
            ):
                if name:
                    one.places[name].append((i, end))
        return one

    def where(self, line: int) -> str:
        spans = ((name, span) for name, its in self.places.items() for span in its)
        return next((name for name, (a, b) in spans if a <= line <= b), "")


def blobs(repo: Path, wanted: Iterable[At]) -> Generator[tuple[At, bytes]]:
    for batch in batched(dict.fromkeys(wanted), 128):
        data = os.fsencode("".join(f"{rev}:{path}\0" for rev, path in batch))
        raw = parity.read(repo, "cat-file", "--batch", "-Z", data=data)
        start = 0
        for key in batch:
            end = raw.index(b"\0", start)
            fields = raw[start:end].split()
            start = end + 1
            if fields[-1] in (b"missing", b"ambiguous"):
                continue
            size = int(fields[-1])
            body = raw[start : start + size]
            if fields[1] == b"blob" and b"\0" not in body:
                yield key, body
            start += size + 1


def contents(repo: Path, wanted: Iterable[At]) -> dict[At, File]:
    return {at: File.read(at[1], body.decode(errors="replace")) for at, body in blobs(repo, wanted)}  # fmt: skip


def names(repo: Path, rev: str) -> list[str]:
    raw = parity.read(repo, "ls-tree", "-r", "-z", "--name-only", rev)
    return [os.fsdecode(one) for one in raw.split(b"\0") if one]


def named(path: str, there: Collection[str]) -> str:
    if path in there:
        return path
    tail = "/" + path.rpartition("/")[2]
    its = [one for one in there if f"/{one}".endswith(tail)]
    found = [one for one in its if f"/{one}".endswith("/" + path) or f"/{path}".endswith("/" + one)]  # fmt: skip
    return found[0] if len(found) == 1 else ""


def _mends(repo: Path, tips: Iterable[str], since: float, skip: str = "") -> tuple[dict[str, str], set[str], set[str]]:  # fmt: skip
    heads = sorted(set(tips) - {""})
    if not heads:
        return {}, set(), set()
    revisions = [*heads, *(["^" + skip] if skip else [])]
    raw = parity.read(repo, "log", "--no-show-signature", "--stdin", "--grep=^Mends:", "--grep=^This reverts commits\\? ", f"--since=@{int(since)}", "--format=%H%n%B%x00", data=lines(revisions))  # fmt: skip
    result: dict[str, str] = {}
    back, by = set[str](), set[str]()
    for block in raw.decode(errors="replace").split("\0"):
        oid, _, body = block.strip().partition("\n")
        if oid not in back:
            if names := reverts(body):
                back |= _brought(repo, names)
                by.add(oid)
            for key in mended(body):
                result.setdefault(key, oid)
    return result, back, by


def mended(text: str) -> list[str]:
    return [key for row in _MENDS.findall(text) for key in re.findall("[0-9a-f]{8}", row)]  # fmt: skip


def reverts(text: str) -> set[str]:
    return {one for its in _BACK.findall(text) for one in re.findall("[0-9a-f]{7,64}", its)}  # fmt: skip


def _brought(repo: Path, names: Collection[str]) -> set[str]:
    full = {*who_has.commits_of(repo, sorted(names))} - {""} if names else set[str]()
    return full.union(*(parity.read(repo, "rev-list", one, f"^{one}^1", "--", missing=True).decode().split() for one in full))  # fmt: skip


def repairs(repo: Path, live: str, now: float) -> dict[str, str]:
    return _mends(repo, [live], now - _DAYS_S)[0]


def ahead(repo: Path, live: str, now: float) -> dict[str, str]:
    lines_ = "--branches", "--remotes", f"--glob={shared.AREA}/*/{shared.HEADS}/*"
    return _mends(repo, lines_, now - _DAYS_S, live)[0]


def taken_back(repo: Path, version: str, now: float) -> tuple[set[str], set[str]]:
    return _mends(repo, [version], now - _DAYS_S)[1:]


def alike(repo: Path, commit: str, others: Collection[str]) -> bool:
    [full] = who_has.commits_of(repo, [commit])
    if not full or full in others:
        return bool(full)
    ids = parity._patch_ids(repo, [full, *sorted(others)]).decode().split()  # pyright: ignore[reportPrivateUsage]
    return full in ids and ids.count(ids[ids.index(full) - 1]) > 1


def undone(repo: Path, base: str, commit: str, by: Collection[str]) -> bool:
    how = ("diff", "-U0", "--no-renames", "--no-ext-diff", "--no-color")

    def lines_(a: str, b: str) -> dict[bytes, set[bytes]]:
        rows = parity.read(repo, *how, a, b, missing=True).splitlines()
        return {sign: {row[1:].strip() for row in rows if row[:1] == sign and row[:4] not in (b"+++ ", b"--- ") and len(row[1:].strip()) > _SHORT} for sign in (b"+", b"-")}  # fmt: skip

    came = lines_(base, commit)[b"+"]
    if len(came) < _ENOUGH:
        return False
    return any(len(came & (went[b"-"] - went[b"+"])) >= _MOST * len(came) for went in (lines_(f"{one}^1", one) for one in by))  # fmt: skip


def publication(repo: Path, live: str, wanted: set[str]) -> dict[str, str]:
    if not live or not wanted:
        return {}
    numbers = sorted(wanted)
    full = dict(zip(numbers, who_has.commits_of(repo, numbers), strict=True))
    commits = sorted(set(full.values()) - {""})
    if not commits:
        return {}
    outside = parity.outside(repo, commits, [live])
    here = {c: c for c in commits if c not in outside}
    pending = set(commits) & outside.keys()
    if pending:
        start = (
            parity.read(
                repo, "merge-base", "--octopus", live, *sorted(pending), missing=True
            )
            .decode()
            .strip()
        )
        if start and start != live:
            past = parity.outside(repo, [live], [start])
            changes = [c for c, parents in past.items() if len(parents) == 1]
            ids = parity._patch_ids(repo, [*changes, *sorted(pending)])  # pyright: ignore[reportPrivateUsage]
            by_patch: dict[str, str] = {}
            matches: dict[str, str] = {}
            for row in ids.decode().splitlines():
                patch, oid = row.split()
                if oid in past:
                    by_patch.setdefault(patch, oid)
                elif patch in by_patch:
                    matches[oid] = by_patch[patch]
            if matches:
                behind = _included(outside | past, matches.items())
                here.update((a, b) for a, b in matches.items() if (a, b) not in behind)
    return {word: here[c] for word, c in full.items() if c in here}


def carried(repo: Path, live: str, commits: Collection[str]) -> set[str]:
    stands = stands_there(repo, [(one, live) for one in commits])
    return {oid for (oid, _), (has, many) in stands.items() if many >= _ENOUGH and has >= _MOST * many}  # fmt: skip


COUNTS: Final = 2


def stands_there(repo: Path, pairs: Collection[tuple[str, str]], *, without: Collection[str] = ()) -> dict[tuple[str, str], tuple[int, int]]:  # fmt: skip
    if not pairs:
        return {}
    added = defaultdict[str, dict[str, list[bytes]]](lambda: defaultdict(list))
    raw = parity.read(repo, "log", "--no-walk", "--stdin", "--no-show-signature", "-m", "--first-parent", "-U0", "--no-renames", "--no-ext-diff", "--no-color", "--format=%x00%H", data=lines(sorted({one for one, _ in pairs})))  # fmt: skip
    for block in raw.split(b"\0")[1:]:
        oid, path = block[: block.index(b"\n")].decode(), ""
        for row in block.splitlines()[1:]:
            if row[:4] == b"+++ ":
                path = os.fsdecode(row[6:]) if row[4:6] == b"b/" else ""
            elif row[:1] == b"+" and path and path not in without and len(line := row[1:].strip()) > _SHORT:  # fmt: skip
                added[oid][path].append(line)
    wanted = {at for oid, live in pairs for path in added.get(oid, ()) for at in ((live, path), (f"{oid}^", path))}  # fmt: skip
    there = {at: {*map(bytes.strip, body.splitlines())} for at, body in blobs(repo, wanted)}  # fmt: skip
    found: dict[tuple[str, str], tuple[int, int]] = {}
    for oid, live in pairs:
        new = {(path, row) for path, rows in added.get(oid, {}).items() for row in rows if row not in there.get((f"{oid}^", path), ())}  # fmt: skip
        if new:
            found[oid, live] = sum(row in there.get((live, path), ()) for path, row in new), len(new)  # fmt: skip
    return found


def deleted(repo: Path, live: str, days: int) -> set[str]:
    raw = parity.read(repo, "log", "--first-parent", "-m", f"--since={days}.days", "--diff-filter=D", "--name-only", "--no-renames", "-z", "--format=", live)  # fmt: skip
    names = {os.fsdecode(one.strip(b"\n")) for one in raw.split(b"\0")} - {""}
    if not names:
        return names
    now = parity.read(repo, "ls-tree", "-r", "-z", "--name-only", live).split(b"\0")
    return names - {os.fsdecode(one) for one in now}


def files_of(repo: Path, commits: Collection[str]) -> dict[str, list[str]]:
    if not commits:
        return {}
    raw = parity.read(repo, "log", "--no-walk=unsorted", "--name-only", "--no-renames", "-z", "--format=%x01%H", *commits)  # fmt: skip
    found: dict[str, list[str]] = {}
    for block in raw.split(b"\x01")[1:]:
        commit, *names = block.split(b"\0")
        found[commit.decode("ascii").strip()] = [os.fsdecode(name) for one in names if (name := one.strip(b"\n"))]  # fmt: skip
    return found


def line_of(repo: Path, live: str, most: int) -> list[tuple[str, float, set[str]]]:
    raw = parity.read(repo, "log", "--first-parent", "-m", "-n", str(most), "--name-only", "--no-renames", "-z", "--format=%x01%H%x00%ct%x00", live)  # fmt: skip
    found: list[tuple[str, float, set[str]]] = []
    for block in raw.split(b"\x01")[1:]:
        commit, when, *names = block.split(b"\0")
        found.append((commit.decode("ascii"), float(when), {os.fsdecode(name) for one in names if (name := one.strip(b"\n"))}))  # fmt: skip
    return found


def _included(
    history: Mapping[str, list[str]], pairs: Collection[tuple[str, str]]
) -> set[tuple[str, str]]:
    tips = sorted({a for a, _ in pairs})
    bits = {oid: 1 << i for i, oid in enumerate(tips)}
    has = dict(bits)
    remaining = {b for _, b in pairs}
    for oid, parents in history.items():
        remaining.discard(oid)
        if not remaining:
            break
        for parent in parents:
            has[parent] = has.get(parent, 0) | has.get(oid, 0)
    return {(a, b) for a, b in pairs if has.get(b, 0) & bits[a]}
