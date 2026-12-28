"""What this machine saw of each release, by repository and exact commit, even where nobody worked here."""

import math
import os
import tomllib
from collections.abc import Mapping
from hashlib import sha256
from pathlib import Path
from typing import Any, cast

from harness_core import files, live, own_changes, parity, paths, ways, ways_go, who_has
from harness_core.errors import HarnessError
from harness_core.leak.repository import OID

from . import result_rows

type Row = dict[str, Any]


def _history(
    state: Path, repo: str, first: int, end: int
) -> list[tuple[live.Run, int]]:
    """Read the same snapshot as live.runs without creating its store or changing permissions."""
    if not OID.fullmatch(repo):
        raise HarnessError("live_no_repository")
    path = state / "live" / repo[:16] / "runs.json"
    data = files.read_state(path, base=state, default={"runs": []})
    if not isinstance(data, dict) or not isinstance(rows := data.get("runs"), list):
        raise HarnessError("state_file_invalid", paths=[path])
    found = list[tuple[live.Run, int]]()
    known = live.Run.__dataclass_fields__
    for row in rows:
        if (
            not isinstance(row, dict)
            or not isinstance(row.get("id"), str)
            or not isinstance(row.get("new"), str)
            or not isinstance(row.get("old"), str)
            or not isinstance(row.get("places", {}), dict)
            or not isinstance(row.get("away", {}), dict)
            or not isinstance(row.get("missed", []), list)
            or not isinstance(row.get("notes", []), list)
        ):
            raise HarnessError("state_file_invalid", paths=[path])
        try:
            one = live.Run(**{k: v for k, v in cast(Row, row).items() if k in known})
        except TypeError:
            raise HarnessError("state_file_invalid", paths=[path]) from None
        if (
            not one.id
            or not OID.fullmatch(one.new)
            or len(one.new) != len(repo)
            or any(
                type(t) not in (int, float) or not 0 <= t < math.inf
                for t in (one.at, one.seen_at, one.ended)
            )
        ):
            raise HarnessError("state_file_invalid", paths=[path])
        at = max(one.at, one.seen_at, one.ended)
        if first <= at < end:
            found.append((one, int(at)))
    return found


def _outcome(one: live.Run) -> str:
    """A run can finish LIVE with just one place on the new commit."""
    if one.unsure is not False or not one.ended or one.ended < one.at:
        return "unknown"
    if one.state == live.BACK:
        return "back"
    if one.state in (live.NOT_OUT, live.NO_WAY):
        return "failed"
    if (
        one.state != live.LIVE
        or one.new == one.old
        or not int(one.seen_at)
        or not one.at <= one.seen_at <= one.ended
        or one.new not in one.places.values()
    ):
        return "unknown"
    if one.away or one.missed or any(at != one.new for at in one.places.values()):
        return "partial"
    # An interrupted watch leaves a reason. With several places, one can go
    # back after the last snapshot, leaving only a note. Never parse its words.
    if one.why != "" or (len(one.places) > 1 and one.notes):
        return "unknown"
    return "live"


def _batches(
    root: Path, repo: str, pairs: set[tuple[str, str]]
) -> dict[tuple[str, str], list[list[Any]]]:
    """One walk of the release line. A file survives only up to the next change to its path.

    Use Git's first-parent diffs including merges, renames as deletion and
    addition. If we cannot walk all the way to the recorded old revision,
    only the observed tip is evidence. Never infer a ticket from ancestry.
    """
    if not pairs:
        return {}
    tips = {new for _, new in pairs}
    bases = {old for old, _ in pairs} - tips
    if not bases:
        return {}
    # Excluding every base also excludes any earlier release behind a
    # later base. Walk to the shared lower boundary once, then check
    # each run's own endpoints below.
    if len(bases) > 1:
        common = (
            parity.read(root, "merge-base", "--octopus", *sorted(bases), missing=True)
            .decode()
            .strip()
        )
        if not OID.fullmatch(common):
            return {}
        bases = {common}
    raw = parity.read(
        root,
        "log",
        "--stdin",
        "--first-parent",
        "--exclude-first-parent-only",
        "--diff-merges=first-parent",
        "--no-renames",
        "--name-only",
        "-z",
        "--no-show-signature",
        "--format=%x00%H%x00%P",
        data="".join(
            f"{name}\n" for name in [*tips, *("^" + b for b in bases)]
        ).encode(),
    )
    changes: dict[str, tuple[str, list[str]]] = {}
    for block in raw.strip(b"\0").split(b"\0\0") if raw else ():
        commit, _, tail = block.partition(b"\0")
        parents, _, names = tail.partition(b"\0")
        keys = [
            result_rows.file_key(repo, os.fsdecode(path))
            for path in names.removeprefix(b"\n").split(b"\0")
            if path
        ]
        changes[commit.decode()] = parents.partition(b" ")[0].decode(), keys
    found: dict[tuple[str, str], list[list[Any]]] = {}
    for old, new in pairs:
        at, seen, batch = new, set[str](), list[list[Any]]()
        while at != old and at in changes:
            parent, paths_ = changes[at]
            batch.append([at, [p for p in paths_ if p not in seen]])
            seen.update(paths_)
            at = parent
        if at == old and len(batch) > 1:
            found[old, new] = batch[::-1]
    return found


def collect(
    config: paths.HarnessPaths, repos: Mapping[str, Path], first: int, end: int
) -> list[Row]:
    """Latest evidence in [first, end). A later rollback replaces the same run, keeping its original sighting."""
    found = list[Row]()
    for repo, root in repos.items():
        selected = _history(config.state, repo, first, end)
        if not selected:
            continue
        if own_changes.identity(root) != repo:
            raise HarnessError("live_no_repository")
        names = sorted(
            {
                oid
                for one, _ in selected
                for oid in (one.old, one.new)
                if OID.fullmatch(oid)
            }
        )
        # The batch peels tags. Only a commit named by its own full ID counts.
        commits = who_has.commits_of(root, names)
        exact = {name for name, oid in zip(names, commits, strict=True) if name == oid}
        batches = _batches(
            root,
            repo,
            {
                (x.old, x.new)
                for x, _ in selected
                if x.old in exact and x.new in exact and x.old != x.new
            },
        )
        for one, at in selected:
            batch = batches.get((one.old, one.new))
            found.append(
                {
                    "id": sha256(f"{repo}\0{one.new}\0{one.id}".encode()).hexdigest(),
                    "repo": repo,
                    "revision": one.new,
                    "state": _outcome(one) if one.new in exact else "unknown",
                    "at": at,
                    "seen": int(one.seen_at),
                    **({"batch": batch} if batch else {}),
                }
            )
    return sorted(found, key=lambda row: (row["at"], row["id"]))


def _plans(root: Path, revisions: set[str]) -> dict[str, set[str]]:
    """Read the committed plans for all these versions in one Git call."""
    names = sorted(revisions)
    data = "".join(f"{name}:.harness.toml\0" for name in names).encode()
    raw = parity.read(root, "cat-file", "--batch", "-Z", data=data)
    plans: dict[str, set[str]] = {}
    start = 0
    for name in names:
        end = raw.index(b"\0", start)
        header = raw[start:end].split()
        start = end + 1
        if header[-1] == b"missing":
            continue
        size = int(header[-1])
        body = raw[start : start + size]
        start += size + 1
        if header[1] != b"blob":
            continue
        try:
            table = tomllib.loads(body.decode()).get("ways")
            if isinstance(table, dict):
                plans[name] = set(ways.plan(cast(Row, table)).ways)
        except HarnessError, ValueError, OverflowError:
            # Invalid or missing committed declarations cannot prove coverage.
            plans[name] = set()
    return plans


def _passed(row: Row, required: set[str]) -> bool:
    results: dict[str, Row] = row.get("ways", {})
    if (
        row.get("why") != ""
        or not required
        or type(results) is not dict
        or not required <= results.keys()
    ):
        return False
    for name, value in results.items():
        if type(value) is not dict or type(value.get("notes")) is not list:
            return False
        if name not in required:
            if value["notes"] != [ways.NO_MORE]:
                return False
        elif ways.NO_MORE in value["notes"] or value.get("state") not in (
            ways_go.SAME,
            ways_go.ASKED,
            ways_go.WORKS,
            ways_go.NEW,
        ):
            return False
    return True


def comparisons(
    config: paths.HarnessPaths, repos: Mapping[str, Path], first: int, end: int
) -> list[Row]:
    """Resolve ties in local store order. Neither names nor answers leave the machine."""
    found: list[Row] = []
    for repo, root in repos.items():
        # harness: allow-loop-io one store and two Git batches per repository, irrespective of runs
        path = ways._store(config, root)  # pyright: ignore[reportPrivateUsage]
        data = cast(
            Row, files.read_state(path, base=config.state, default={"runs": []})
        )
        if type(data) is not dict or type(data.get("runs")) is not list:
            raise HarnessError("state_file_invalid", paths=[path])
        latest: dict[tuple[str, int], Row] = {}
        for row in cast(list[Row], data["runs"]):
            if (
                type(row) is not dict
                or type(row.get("at")) is not int
                or not isinstance(row.get("new"), str)
                or not OID.fullmatch(row["new"])
            ):
                raise HarnessError("state_file_invalid", paths=[path])
            if first <= row["at"] < end:
                latest[row["new"], row["at"]] = row
        if not latest:
            continue
        names = {
            oid
            for r in latest.values()
            for oid in (r.get("old"), r["new"])
            if isinstance(oid, str) and OID.fullmatch(oid)
        }
        exact = set(own_changes.here(root, names))
        plans = _plans(root, {name for name, _ in latest} & exact)
        for (new, _), row in latest.items():
            old = row.get("old")
            ok = (
                isinstance(old, str)
                and old != new
                and old in exact
                and _passed(row, plans.get(new, set()))
            )
            found.append({"repo": repo, "revision": new, "at": row["at"], "ok": ok})
    return found
