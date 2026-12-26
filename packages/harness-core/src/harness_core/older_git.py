"""The live line of a repository, the function of a finding, its author and commits that end it."""

import os
import re
from collections import defaultdict
from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass, field
from itertools import batched
from pathlib import Path
from typing import Final, NamedTuple

from harness_core import migration_map, own_changes, parity, reach, shared, who_has
from harness_core.leak.repository import lines
from harness_core.neighbours import Row
from harness_core.older import COMMIT, WEEK, Fault
from harness_core.threads import Address

type At = tuple[str, str]
type Spot = tuple[str, str, int]
type Sample = dict[str, int]
_PICK: Final = re.compile(r"^\(cherry picked from commit ([0-9a-f]{7,64})\)", re.M)
_MENDS: Final = re.compile(
    r"^Mends:[ \t]+([0-9a-f]{8}(?:[ \t]+[0-9a-f]{8})*)[ \t]*$", re.M
)
_HEAD: Final = re.compile(
    r"^\s*(?:export (?:default )?)?(?:pub )?(?:async )?(?:class|def|func|fn|function|interface|struct|trait|module|enum)\b"
)
_BLAME: Final = re.compile(r"^([0-9a-f]{40,64}) \d+ (\d+) (\d+)$")


class Version(NamedTuple):
    tip: str
    refs: dict[str, str]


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
    return Version(next((refs[name] for name in wanted if name in refs), ""), refs)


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

    def where(self, line: int) -> tuple[str, Sample]:
        place, a, b = next(
            (
                (name, a, b)
                for name, spans in self.places.items()
                for a, b in spans
                if a <= line <= b
            ),
            ("", 1, len(self.text)),
        )
        found: Sample = {}
        for i in sorted(
            range(max(a, line - 8), min(b, line + 8) + 1), key=lambda n: abs(n - line)
        ):
            text = self.text[i - 1].strip()
            if len(text) >= 6 and not _HEAD.match(text):
                found.setdefault(text, i - line)
            if len(found) == 5:
                break
        return place, found


def contents(repo: Path, wanted: Iterable[At]) -> dict[At, File]:
    """A single request per batch, including names which need not be in that version."""
    found: dict[At, File] = {}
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
                found[key] = File.read(key[1], body.decode(errors="replace"))
            start += size + 1
    return found


def _search(repo: Path, tip: str, samples: Collection[str]) -> list[str]:
    """One search for all missing functions. The lines themselves never go into the exchange."""
    if not samples:
        return []
    raw = parity.read(
        repo,
        "grep",
        "-I",
        "-l",
        "-z",
        "-F",
        "-f",
        "-",
        tip,
        "--",
        data=("\n".join(sorted(samples)) + "\n").encode(),
        missing=True,
    )
    return [os.fsdecode(x).removeprefix(tip + ":") for x in raw.split(b"\0") if x]


def follow(
    repo: Path,
    tip: str,
    files: dict[At, File],
    faults: Mapping[str, Fault],
    samples: Mapping[str, Sample],
) -> dict[str, Fault]:
    """A unique match by surrounding lines survives moves and renames. An ambiguous one stays missing."""
    result: dict[str, Fault] = {}
    missing: dict[str, Fault] = {}
    for key, one in faults.items():
        f = files.get((tip, one.path))
        if (
            f
            and one.line <= len(f.text)
            and not one.gone
            and (sample := samples.get(key))
            and all(
                1 <= one.line + d <= len(f.text)
                and f.text[one.line + d - 1].strip() == s
                for s, d in sample.items()
            )
            and f.where(one.line)[0] == one.place
        ):
            result[key] = one
            continue
        spans = f.places.get(one.place, []) if f else []
        if f and len(spans) == 1:
            a, b = spans[0]
            sample = samples.get(key, {})
            line = next(
                (
                    i - sample[s]
                    for i in range(a, b + 1)
                    if (s := f.text[i - 1].strip()) in sample
                    and a <= i - sample[s] <= b
                ),
                max(a, min(b, one.line)),
            )
            result[key] = one._replace(gone=False, line=line)
        elif f and not one.place and not samples.get(key) and len(f.text) >= one.line:
            result[key] = one._replace(gone=False)
        else:
            missing[key] = one
    if not missing:
        return result
    needles = defaultdict[str, list[tuple[str, int]]](list)
    for key in missing:
        for line, offset in samples.get(key, {}).items():
            needles[line].append((key, offset))
    paths = _search(repo, tip, needles.keys())
    votes = defaultdict[str, dict[Spot, int]](lambda: defaultdict(int))
    for batch in batched(paths, 128):
        for (_, path), file in contents(repo, ((tip, path) for path in batch)).items():
            for i, s in enumerate(file.text, 1):
                for key, offset in needles.get(s.strip(), ()):
                    at = i - offset
                    if 0 < at <= len(file.text):
                        place, _ = file.where(at)
                        votes[key][path, place, at] += 1
    for key, one in missing.items():
        best = max(votes[key].values(), default=0)
        wins = [spot for spot, n in votes[key].items() if n == best]
        if len(wins) != 1 or best < min(2, len(samples.get(key, {}))):
            result[key] = one._replace(gone=True)
            continue
        path, place, line = wins[0]
        names = one.names.copy()
        if (one.path, one.place) != (path, place) and [
            one.path,
            one.place,
        ] not in names:
            names.append([one.path, one.place])
        result[key] = one._replace(
            path=path, place=place, line=line, names=names, gone=False
        )
    return result


def _blame(
    repo: Path, tip: str, path: str, wanted: dict[int, list[str]], now: float
) -> dict[str, str]:
    """All wanted lines from one file in a single blame, including a file with many reports."""
    ranges = [arg for n in sorted(wanted) for arg in ("-L", f"{n},{n}")]
    fields = (
        "blame",
        *ranges,
        "--incremental",
        "--no-textconv",
        f"--since=@{int(now - WEEK)}",
        tip,
        "--",
        path,
    )
    raw = parity.read(repo, *fields).decode(errors="replace")
    found: dict[str, str] = {}
    for line in raw.splitlines():
        if hit := _BLAME.match(line):
            start = int(hit[2])
            for n in range(start, start + int(hit[3])):
                for key in wanted.get(n, ()):
                    found[key] = hit[1]
    return found


def _authors(
    repo: Path, tip: str, faults: Collection[Fault], now: float
) -> dict[str, tuple[float, str]]:
    wanted = defaultdict[str, dict[int, list[str]]](lambda: defaultdict(list))
    for one in faults:
        if not one.gone:
            wanted[one.path][one.line].append(one.id)
    by: dict[str, str] = {}
    for path, locations in wanted.items():
        # harness: allow-loop-io git blame takes exactly one file, covering every fault in the file
        by.update(_blame(repo, tip, path, locations, now))
    if not by:
        return {}
    raw = parity.read(
        repo,
        "log",
        "--stdin",
        "--no-walk",
        "--no-show-signature",
        "--format=%H %at%n%B%x00",
        data=lines(sorted(set(by.values()))),
    )
    authors: dict[str, tuple[float, str]] = {}
    for entry in raw.decode(errors="replace").strip().split("\0"):
        if entry.strip():
            head, _, body = entry.strip().partition("\n")
            oid, at = head.split()
            if now - WEEK <= int(at) <= now:
                pick = _PICK.search(body)
                authors[oid] = float(at), pick[1] if pick else oid
    return {key: authors[oid] for key, oid in by.items() if oid in authors}


def writers(
    repo: Path,
    version: Version,
    faults: Collection[Fault],
    people: Mapping[Address, Row],
    now: float,
) -> Row:
    """Follow the origin commit through the branch logs. A shared author name or two possible threads proves nothing."""
    if not people:
        return {one.id: {} for one in faults}
    current = [
        one
        for one in faults
        if one.state == "open" and one.weight in ("CRITICAL", "HIGH")
    ]
    authors = _authors(repo, version.tip, current, now) if version.tip else {}
    wanted = {one.came for one in faults if one.came and COMMIT.fullmatch(one.came)}
    wanted.update(c for _, c in authors.values())
    commits = (
        dict(zip(sorted(wanted), who_has.commits_of(repo, sorted(wanted)), strict=True))
        if wanted
        else {}
    )
    live = publication(
        repo, version.tip, {one.came for one in faults if COMMIT.fullmatch(one.came)}
    )
    known = set(commits.values()) - {""}
    branches = defaultdict[str, set[Address]](set)
    tickets = defaultdict[str, set[Address]](set)
    for who, row in people.items():
        if row["branch"]:
            branches[row["branch"]].add(who)
        if row["ticket"]:
            tickets[row["ticket"]].add(who)
    made = defaultdict[str, set[Address]](set)
    for ref, end in version.refs.items():
        source = shared.named(ref)
        branch = (
            source.rest
            if source and not source.over
            else ref.removeprefix("refs/heads/")
        )
        if branch not in branches:
            continue
        if end in known:
            made[end].update(branches[branch])
        if ref.startswith("refs/heads/"):
            # harness: allow-loop-io one local reflog per working branch, shared across all lines
            log = own_changes.read_log(parity.ref_moves(repo, ref))
            for oid in log.made.keys() & known:
                made[oid].update(branches[branch])
    found: Row = {}
    for one in faults:
        row: Row = {}
        if source_ := authors.get(one.id):
            at, number = source_
            if len(possible := made[commits[number]]) == 1:
                row["author"] = [at, next(iter(possible))]
        if one.came and one.came not in live:
            oid = commits.get(one.came)
            possible = made[oid] if oid else tickets[one.came]
            if len(possible) == 1:
                row["with"] = next(iter(possible))
        found[one.id] = row
    return found


def _mends(
    repo: Path, tips: Iterable[str], since: float, skip: str = ""
) -> dict[str, str]:
    heads = sorted(set(tips) - {""})
    if not heads:
        return {}
    revisions = [*heads, *(["^" + skip] if skip else [])]
    raw = parity.read(
        repo,
        "log",
        "--no-show-signature",
        "--stdin",
        "--grep=^Mends:",
        f"--since=@{int(since)}",
        "--format=%H%n%B%x00",
        data=lines(revisions),
    )
    result: dict[str, str] = {}
    for block in raw.decode(errors="replace").split("\0"):
        oid, _, body = block.strip().partition("\n")
        for row in _MENDS.findall(body):
            for key in row.split():
                result.setdefault(key, oid)
    return result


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


def repairs(
    repo: Path, version: Version, faults: Collection[Fault], returned: Mapping[str, str]
) -> dict[str, tuple[str, bool]]:
    """One history for all open lines. A trailer on a branch establishes a mend but cannot close it."""
    if not faults:
        return {}
    since = min(one.at for one in faults) - 86400
    live = _mends(repo, [version.tip], since)
    # An old trailer must not hide the new repair of a fault reported again.
    live = {k: v for k, v in live.items() if returned.get(k) != v}
    working = _mends(
        repo,
        [
            end
            for ref, end in version.refs.items()
            if ref.startswith("refs/heads/") or shared.named(ref)
        ],
        since,
        version.tip,
    )
    named = {one.id: one.commit or working.get(one.id, "") for one in faults}
    done = publication(
        repo, version.tip, {c for c in named.values() if COMMIT.fullmatch(c)}
    )
    return {
        key: (live.get(key) or done.get(oid, oid), key in live or oid in done)
        for key, oid in named.items()
        if oid or key in live
    }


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


def unique_names(repo: Path, rev: str) -> dict[str, str]:
    """One tree per cited version. An empty path means the short name is ambiguous."""
    names: dict[str, str] = {}
    for raw in parity.read(repo, "ls-tree", "-r", "-z", "--name-only", rev).split(
        b"\0"
    ):
        if raw:
            path = os.fsdecode(raw)
            name = path.rpartition("/")[2]
            names[name] = path if name not in names else ""
    return names
