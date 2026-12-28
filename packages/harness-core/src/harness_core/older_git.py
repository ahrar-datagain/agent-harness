"""The live line of a repository, the function of a finding, and the commits that end one."""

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
    r"^Mends:[ \t]+([0-9a-f]{8}(?:[ \t]+[0-9a-f]{8})*)[ \t]*$", re.M
)
_BACK: Final = re.compile(r"^This reverts commits? ((?:[0-9a-f]{7,64}\b(?:,? and |, )?)+)", re.M)  # fmt: skip
_DAYS_S: Final = 60 * 86_400
"""So far back is looked for what names a repair or takes something back."""
_HEAD: Final = re.compile(
    r"^\s*(?:export (?:default )?)?(?:pub )?(?:async )?(?:class|def|func|fn|function|interface|struct|trait|module|enum)\b"
)
_MOST: Final = 0.9
_ENOUGH, _SHORT = 5, 11
"""A repair that was put together anew is known by nearly all the lines it has added. Fewer than so many, or shorter ones, are no proof."""


ONCE: Final = 100
"""So many commits are compared in one look. 239 of the largest repository took 11 seconds, and a look has 30 for all."""
AWAY: Final = 500
"""So many commits are told at the most of versions that went back, and of what was taken back by hand. One version has about ten."""


class Version(NamedTuple):
    tip: str
    refs: dict[str, str]
    ref: str = ""


def sign(repo: Path) -> tuple[str, str]:
    """Git replaces a loose ref in its folder, or replaces the packed refs or the table list."""
    from harness_core import shared_send

    roots = ("refs/heads", "refs/remotes", shared.AREA)
    return shared_send.sign(parity.store(repo), roots=roots), migration_map.settings_of(
        repo
    ).get("live", "")


def version(repo: Path) -> Version:
    """The configured live line or the published main line. Never substitute a test line."""
    inventory = parity.read(
        repo,
        "for-each-ref",
        "--format=%(objectname)%00%(refname)%00%00%(symref)",
        "refs/heads",
        "refs/remotes",
        f"{shared.AREA}/*/{shared.HEADS}/**",
    )
    refs, _ = parity.ref_inventory(repo, inventory)
    live = migration_map.settings_of(repo).get("live")
    wanted = (
        [parity.REMOTE + live]
        if live
        else ["refs/remotes/origin/main", "refs/remotes/origin/master"]
    )
    ref = next((name for name in wanted if name in refs), "")
    return Version(refs.get(ref, ""), refs, ref)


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
                    # A decorator belongs to the definition below it.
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
        """The function in which a line stands, or nothing outside of one."""
        spans = ((name, span) for name, its in self.places.items() for span in its)
        return next((name for name, (a, b) in spans if a <= line <= b), "")


def blobs(repo: Path, wanted: Iterable[At]) -> Generator[tuple[At, bytes]]:
    """A single request per batch, including names which need not be in that version."""
    for batch in batched(dict.fromkeys(wanted), 128):
        data = os.fsencode("".join(f"{rev}:{path}\0" for rev, path in batch))
        # harness: allow-loop-io one batch of files, not one request per fault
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
    """The one file that somebody means with this. They can have left out its first folders or have written some too many."""
    if path in there:
        return path
    tail = "/" + path.rpartition("/")[2]
    its = [one for one in there if f"/{one}".endswith(tail)]
    found = [one for one in its if f"/{one}".endswith("/" + path) or f"/{path}".endswith("/" + one)]  # fmt: skip
    return found[0] if len(found) == 1 else ""


def _mends(repo: Path, tips: Iterable[str], since: float, skip: str = "") -> tuple[dict[str, str], set[str], set[str]]:  # fmt: skip
    """The newest commit that names each fault as repaired, which commits were taken back there, and by which. Those that were count for
    nothing."""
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
    """The numbers of the faults that a message names as repaired."""
    return [key for row in _MENDS.findall(text) for key in row.split()]


def reverts(text: str) -> set[str]:
    """The commits that a message takes back, each as long as it is written there. By hand many write only the first characters."""
    return {one for its in _BACK.findall(text) for one in re.findall("[0-9a-f]{7,64}", its)}  # fmt: skip


def _brought(repo: Path, names: Collection[str]) -> set[str]:
    """These commits, and of a merge everything that came in with it."""
    full = {*who_has.commits_of(repo, sorted(names))} - {""} if names else set[str]()
    # harness: allow-loop-io once for each commit that was taken back, two in the largest repository in 60 days
    return full.union(*(parity.read(repo, "rev-list", one, f"^{one}^1", "--", missing=True).decode().split() for one in full))  # fmt: skip


def taken_back(repo: Path, version: str, now: float) -> tuple[set[str], set[str]]:
    """What was taken back in this version and hasn't come again since, and the commits that did it."""
    return _mends(repo, [version], now - _DAYS_S)[1:]


def alike(repo: Path, commit: str, others: Collection[str]) -> bool:
    """Whether one of these few commits is the same one, or the same change under another number."""
    [full] = who_has.commits_of(repo, [commit])
    if not full or full in others:
        return bool(full)
    ids = parity._patch_ids(repo, [full, *sorted(others)]).decode().split()  # pyright: ignore[reportPrivateUsage]
    return full in ids and ids.count(ids[ids.index(full) - 1]) > 1


def undone(repo: Path, base: str, commit: str, by: Collection[str]) -> bool:
    """Whether one of these took out nearly all the lines that came between `base` and `commit`. So a piece that was put together anew is
    found too, although nobody has written down under which number it came."""
    how = ("diff", "-U0", "--no-renames", "--no-ext-diff", "--no-color")

    def lines_(a: str, b: str) -> dict[bytes, set[bytes]]:
        rows = parity.read(repo, *how, a, b, missing=True).splitlines()
        return {sign: {row[1:].strip() for row in rows if row[:1] == sign and row[:4] not in (b"+++ ", b"--- ") and len(row[1:].strip()) > _SHORT} for sign in (b"+", b"-")}  # fmt: skip

    came = lines_(base, commit)[b"+"]
    if len(came) < _ENOUGH:
        return False
    # harness: allow-loop-io once for each commit that took something back, two in the largest repository in 60 days
    return any(len(came & (went[b"-"] - went[b"+"])) >= _MOST * len(came) for went in (lines_(f"{one}^1", one) for one in by))  # fmt: skip


def publication(repo: Path, live: str, wanted: set[str]) -> dict[str, str]:
    """Map each known repair to the actual live commit. Compare patches in bulk, as for git cherry."""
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
        # A different number is evidence only when the same change came after the fork.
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
            # With several branches the common base can be much older than one branch.
            # A matching patch already behind that branch does not publish its new repair.
            if matches:
                behind = _included(outside | past, matches.items())
                here.update((a, b) for a, b in matches.items() if (a, b) not in behind)
    return {word: here[c] for word, c in full.items() if c in here}


def carried(repo: Path, live: str, commits: Collection[str]) -> set[str]:
    """Which of these stand on the live line although no commit there is the same: nearly all the lines they have added are in the files
    that they have changed. A lead often puts several repairs together anew."""
    stands = stands_there(repo, [(one, live) for one in commits])
    return {oid for (oid, _), (has, many) in stands.items() if many >= _ENOUGH and has >= _MOST * many}  # fmt: skip


def stands_there(repo: Path, pairs: Collection[tuple[str, str]], *, without: Collection[str] = ()) -> dict[tuple[str, str], tuple[int, int]]:  # fmt: skip
    """Of each commit and a later one: of the lines that the first has added, how many stand in the second in the same file, and how many
    they are. `without` are files that count for nothing. Git is asked twice, however many they are."""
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
    wanted = {(live, path) for oid, live in pairs for path in added.get(oid, ())}
    there = {at: {*map(bytes.strip, body.splitlines())} for at, body in blobs(repo, wanted)}  # fmt: skip
    found: dict[tuple[str, str], tuple[int, int]] = {}
    for oid, live in pairs:
        if its := added.get(oid):
            has = sum(row in there.get((live, path), ()) for path, rows in its.items() for row in rows)  # fmt: skip
            found[oid, live] = has, sum(map(len, its.values()))
    return found


def deleted(repo: Path, live: str, days: int) -> set[str]:
    """The files that the live line has taken out within these days and doesn't have now."""
    raw = parity.read(repo, "log", "--first-parent", "-m", f"--since={days}.days", "--diff-filter=D", "--name-only", "--no-renames", "-z", "--format=", live)  # fmt: skip
    names = {os.fsdecode(one.strip(b"\n")) for one in raw.split(b"\0")} - {""}
    if not names:
        return names
    now = parity.read(repo, "ls-tree", "-r", "-z", "--name-only", live).split(b"\0")
    return names - {os.fsdecode(one) for one in now}


def files_of(repo: Path, commits: Collection[str]) -> dict[str, list[str]]:
    """The files that each of these commits changes."""
    if not commits:
        return {}
    raw = parity.read(repo, "log", "--no-walk=unsorted", "--name-only", "--no-renames", "-z", "--format=%x01%H", *commits)  # fmt: skip
    found: dict[str, list[str]] = {}
    for block in raw.split(b"\x01")[1:]:
        commit, *names = block.split(b"\0")
        found[commit.decode("ascii").strip()] = [os.fsdecode(name) for one in names if (name := one.strip(b"\n"))]  # fmt: skip
    return found


def line_of(repo: Path, live: str, most: int) -> list[tuple[str, float, set[str]]]:
    """The last commits of the live line itself, the newest first: when each was written, and the files that it changes there."""
    raw = parity.read(repo, "log", "--first-parent", "-m", "-n", str(most), "--name-only", "--no-renames", "-z", "--format=%x01%H%x00%ct%x00", live)  # fmt: skip
    found: list[tuple[str, float, set[str]]] = []
    for block in raw.split(b"\x01")[1:]:
        commit, when, *names = block.split(b"\0")
        found.append((commit.decode("ascii"), float(when), {os.fsdecode(name) for one in names if (name := one.strip(b"\n"))}))  # fmt: skip
    return found


class Repairs(NamedTuple):
    of: dict[str, tuple[str, bool]]
    """The repair of each fault that has one, and whether it is live."""
    checked: dict[str, str]
    """For each commit that was asked about the one on the live line that is the same, or nothing."""
    back: list[str]
    """What was taken back in the version that runs."""
    more: bool
    """Whether the next look has to go on with it."""
    away: list[str]
    """What ran in a version that went back, and doesn't run now. It is as good as before, and runs again with the next version."""


def repairs(repo: Path, version: Version, runs: str, gone: Collection[str], faults: Mapping[str, str], checked: Mapping[str, str], now: float) -> Repairs:  # fmt: skip
    """The repair of each of these faults, by the commit that somebody has named for it, if any. A `Mends:` on a branch or on the main line
    says that there is a repair, and only the version that runs says that the fault is gone (`runs`, as `running` knows it, and `gone` are
    those that went back). `checked` is what was asked before of the same one."""
    since = now - _DAYS_S
    live, back, _ = _mends(repo, [runs], since)
    heads = [end for ref, end in version.refs.items() if ref.startswith("refs/heads/") or shared.named(ref)]  # fmt: skip
    working, *_ = _mends(repo, [*heads, version.tip], since, runs)
    named_ = {key: working.get(key) or commit for key, commit in faults.items()}
    known = {one for one in named_.values() if COMMIT.fullmatch(one)}
    done = {word: oid for word, oid in checked.items() if word in known}
    more = False
    if runs and (new := sorted(known - done.keys())):
        # One that this machine doesn't have yet is asked for again.
        full = {word: oid for word, oid in zip(new, who_has.commits_of(repo, new), strict=True) if oid}  # fmt: skip
        more = len(full) > ONCE
        now_ = [*full][:ONCE]
        there = publication(repo, runs, {*now_})
        same_lines = carried(
            repo, runs, {full[one] for one in now_ if one not in there}
        )
        done |= {word: there.get(word) or (full[word] if full[word] in same_lines else "") for word in now_}  # fmt: skip
    of: dict[str, tuple[str, bool]] = {}
    for key, oid in named_.items():
        # One that was named for it goes first: an earlier one that is live too may not have held.
        here = done.get(oid, "")
        if here and here not in back:
            of[key] = here, True
        elif key in live or oid:
            of[key] = live.get(key) or oid, key in live
    here_ = [one for one in who_has.commits_of(repo, sorted(gone)) if one] if gone and runs else []  # fmt: skip
    away = parity.outside(repo, here_, [runs]) if here_ else {}
    return Repairs(of, done, sorted(back)[:AWAY], more, sorted(away)[:AWAY])


def contains(repo: Path, pairs: Collection[tuple[str, str]]) -> set[tuple[str, str]]:
    """Which cited versions already include the published repair. Each requested version is one bit."""
    if not pairs:
        return set()
    return _included(parity.outside(repo, sorted({a for a, _ in pairs}), []), pairs)


def _included(
    history: Mapping[str, list[str]], pairs: Collection[tuple[str, str]]
) -> set[tuple[str, str]]:
    """Parents follow their children in the history. Carry all requested tips down it together."""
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
